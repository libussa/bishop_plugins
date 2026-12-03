###
# Copyright (c) 2026, libussa
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
#   * Redistributions of source code must retain the above copyright notice,
#     this list of conditions, and the following disclaimer.
#   * Redistributions in binary form must reproduce the above copyright notice,
#     this list of conditions, and the following disclaimer in the
#     documentation and/or other materials provided with the distribution.
#   * Neither the name of the author of this software nor the name of
#     contributors to this software may be used to endorse or promote products
#     derived from this software without specific prior written consent.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED.  IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

###


import io
import json
import os
import tempfile
import time
from unittest.mock import patch
from urllib import error as urlerror, parse
from urllib.error import HTTPError as UrllibHTTPError

from apiclient.errors import HttpError

import supybot.irclib as irclib
import supybot.utils as utils
from supybot.test import *

from ListenBrainz.plugin import ListenBrainzDB


ROYKSOPP = '1c70a3fc-fa3c-4be1-8b55-c3192db8a884'
WAX_TAILOR = 'c24b47a1-2f52-44f3-a3c6-374dca844731'


def listens_payload(*listens):
    return {'payload': {'count': len(listens), 'listens': list(listens),
                        'user_id': 'rob'}}


def listen(artist='Röyksopp', track='Some Resolve', album=None,
           mbids=None, listened_at=None, origin_url=None):
    metadata = {'artist_name': artist, 'track_name': track,
                'additional_info': {}}
    if album:
        metadata['release_name'] = album
    if mbids:
        metadata['mbid_mapping'] = {'artist_mbids': mbids}
    if origin_url:
        metadata['additional_info']['origin_url'] = origin_url
    item = {'track_metadata': metadata}
    if listened_at is not None:
        item['listened_at'] = listened_at
    return item


def artist_tags(mbid, *tags):
    return {'artist_mbid': mbid, 'tag': {'artist': [
        {'artist_mbid': mbid, 'tag': tag, 'count': count}
        for tag, count in tags]}}


def stats_payload(*artists):
    return {'payload': {'artists': [
        {'artist_name': name, 'artist_mbid': mbid, 'listen_count': count}
        for name, mbid, count in artists]}}


class FakeResponse:
    def __init__(self, payload, headers=None, body=None):
        self.body = (body if body is not None
                     else json.dumps(payload).encode('utf-8'))
        self.headers = headers or {}

    def read(self):
        return self.body

    def close(self):
        pass


def http_error(code, body, headers=None):
    cause = UrllibHTTPError('https://api.listenbrainz.org', code, 'error',
                            headers or {},
                            io.BytesIO(json.dumps(body).encode()))
    error = utils.web.Error('HTTP Error %s' % code)
    error.__cause__ = cause
    return error


class FakeHttpResponse(dict):
    def __init__(self, status=403, reason='Forbidden'):
        super().__init__()
        self.status = status
        self.reason = reason


class FailingYouTube:
    def __init__(self, counter, error):
        self.counter = counter
        self.error = error

    def search(self):
        return self

    def list(self, **kwargs):
        return self

    def execute(self, num_retries=0):
        self.counter['execute'] += 1
        raise self.error


class ListenBrainzTestCase(PluginTestCase):
    plugins = ('ListenBrainz',)

    def setUp(self):
        PluginTestCase.setUp(self)
        conf.supybot.plugins.ListenBrainz.token.setValue('')
        conf.supybot.plugins.ListenBrainz.youtubeApiKey.setValue('')
        conf.supybot.plugins.ListenBrainz.fetchYouTubeLink.setValue(False)
        self.requests = []

    def api(self, handlers):
        """Mocks getUrlFd, dispatching on the API path. A handler returns a
        payload (JSON-encoded), a FakeResponse, None (HTTP 204) or raises.
        Users without a stats/user/<user>/artists handler have no stats."""
        def get_url(url, headers=None, timeout=None):
            parsed = parse.urlparse(url)
            self.assertEqual(parsed.netloc, 'api.listenbrainz.org')
            self.assertIn('bishop-plugins-ListenBrainz/',
                          headers['User-Agent'])
            path = parse.unquote(parsed.path[len('/1/'):])
            query = parse.parse_qs(parsed.query)
            self.requests.append((path, query, headers))
            if (path not in handlers and path.startswith('stats/user/')
                    and path.endswith('/artists')):
                payload = None
            else:
                payload = handlers[path](query)
            if isinstance(payload, FakeResponse):
                return payload
            response = FakeResponse(payload)
            if payload is None:
                response.body = b''
            return response
        return patch('ListenBrainz.plugin.utils.web.getUrlFd',
                     side_effect=get_url)

    def add_channel_user(self, channel, nick, lb_user=None):
        state = self.irc.state.channels.setdefault(
            channel, irclib.ChannelState())
        state.addUser(nick)
        hostmask = '%s!%s@example.invalid' % (nick, nick.lower())
        self.irc.state.nicksToHostmasks[nick] = hostmask
        if lb_user is not None:
            self.irc.getCallback('ListenBrainz').db.set(hostmask, lb_user)

    def testDatabaseCorruptionIsNotOverwritten(self):
        fd, path = tempfile.mkstemp()
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(b'not a pickle')
            db = ListenBrainzDB(path)
            self.assertEqual(db.db, {})
            db.db['user'] = 'lb-user'
            db.flush()
            with open(path, 'rb') as f:
                self.assertEqual(f.read(), b'not a pickle')
        finally:
            os.remove(path)

    def testNowPlayingWithTags(self):
        handlers = {
            'user/rob/playing-now': lambda q: listens_payload(listen(
                album='Profound Mysteries II', mbids=[ROYKSOPP],
                origin_url='https://open.spotify.com/track/x')),
            'metadata/artist/': lambda q: [artist_tags(
                ROYKSOPP, ('ambient', 1), ('seen live', 9),
                ('trip hop', 2))],
        }
        with self.api(handlers):
            self.assertResponse(
                'np rob',
                'Röyksopp — Some Resolve '
                '— trip hop, ambient — '
                'https://open.spotify.com/track/x')
        queries = {path: query for path, query, _ in self.requests}
        self.assertNotIn('metadata/lookup/', queries)
        self.assertEqual(queries['metadata/artist/']['inc'], ['tag'])

    def testNowPlayingFallsBackToLastListen(self):
        handlers = {
            'user/rob/playing-now': lambda q: listens_payload(),
            'user/rob/listens': lambda q: listens_payload(listen(
                listened_at=int(time.time()) - 3600)),
        }
        with self.api(handlers):
            self.assertResponse(
                'np rob', 'Röyksopp — Some Resolve — an hour ago')
        self.assertEqual(self.requests[1][1]['count'], ['1'])

    def testNowPlayingLooksUpMbidsOnlyWithToken(self):
        handlers = {
            'user/rob/playing-now': lambda q: listens_payload(listen()),
            'metadata/lookup/': lambda q: {'artist_mbids': [ROYKSOPP]},
            'metadata/artist/': lambda q: [artist_tags(
                ROYKSOPP, ('synth-pop', 2))],
        }
        with self.api(handlers):
            self.assertResponse('np rob', 'Röyksopp — Some Resolve')
            self.assertEqual(len(self.requests), 2)
            self.assertNotIn('Authorization', self.requests[0][2])

            conf.supybot.plugins.ListenBrainz.token.setValue('secret')
            self.assertResponse(
                'np rob', 'Röyksopp — Some Resolve — synth-pop')
        path, query, headers = self.requests[3]
        self.assertEqual(path, 'metadata/lookup/')
        self.assertEqual(query['recording_name'], ['Some Resolve'])
        self.assertEqual(headers['Authorization'], 'Token secret')

    def testNowPlayingShowsCachedArtistListenCount(self):
        handlers = {
            'user/rob/playing-now': lambda q: listens_payload(listen(
                artist='Röyksopp & Robyn', mbids=[ROYKSOPP])),
            'metadata/artist/': lambda q: [],
            'stats/user/rob/artists': lambda q: stats_payload(
                ('Röyksopp', ROYKSOPP, 310), ('Wax Tailor', WAX_TAILOR, 12)),
        }
        with self.api(handlers):
            self.assertResponse(
                'np rob', 'Röyksopp & Robyn — Some Resolve — 310x')
            handlers['user/rob/playing-now'] = lambda q: listens_payload(
                listen(artist='wax tailor', track='Que Sera'))
            self.assertResponse('np rob', 'wax tailor — Que Sera — 12x')
        stats = [q for path, q, _ in self.requests
                 if path == 'stats/user/rob/artists']
        self.assertEqual(stats, [{'count': ['1000'], 'range': ['all_time']}])

    def testRateLimitedRequestIsRetriedAfterReset(self):
        calls = []

        def playing_now(query):
            calls.append(query)
            if len(calls) == 1:
                raise http_error(429, {'error': 'Too many requests'},
                                 {'X-RateLimit-Remaining': '0',
                                  'X-RateLimit-Reset-In': '3'})
            return FakeResponse(listens_payload(listen()),
                                {'X-RateLimit-Remaining': '9',
                                 'X-RateLimit-Reset-In': '3'})

        plugin = self.irc.getCallback('ListenBrainz')
        with patch.object(plugin, 'sleep') as sleep:
            with self.api({'user/rob/playing-now': playing_now}):
                self.assertResponse('np rob', 'Röyksopp \u2014 Some Resolve')
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleep.call_count, 1)
        self.assertTrue(0 < sleep.call_args[0][0] <= 3)

    def testDroppedConnectionIsRetriedOnce(self):
        calls = []

        def playing_now(query):
            calls.append(query)
            if len(calls) == 1:
                reset = urlerror.URLError(ConnectionResetError(104, 'reset'))
                raise utils.web.Error('reset') from reset
            return listens_payload(listen())

        with self.api({'user/rob/playing-now': playing_now}):
            self.assertResponse('np rob', 'R\u00f6yksopp \u2014 Some Resolve')
        self.assertEqual(len(calls), 2)

    def testInvalidResponseIsRetriedTwiceAfterWaiting(self):
        calls = []

        def playing_now(query):
            calls.append(query)
            if len(calls) <= 2:
                return FakeResponse(None, body=b'<html>Bad Gateway</html>')
            return listens_payload(listen())

        plugin = self.irc.getCallback('ListenBrainz')
        with patch.object(plugin, 'sleep') as sleep:
            with self.api({'user/rob/playing-now': playing_now}):
                self.assertResponse('np rob',
                                    'R\u00f6yksopp \u2014 Some Resolve')
        self.assertEqual(len(calls), 3)
        self.assertEqual([c.args for c in sleep.call_args_list],
                         [(2,), (2,)])

    def testRepeatedInvalidResponseReachesIrc(self):
        handlers = {'user/rob/playing-now': lambda q: FakeResponse(
            None, body=b'<html>Bad Gateway</html>')}
        plugin = self.irc.getCallback('ListenBrainz')
        with patch.object(plugin, 'sleep'):
            with self.api(handlers):
                msg = self.assertError('np rob')
        self.assertIn('invalid response', msg.args[1])
        self.assertEqual(len(self.requests), 3)

    def testTimeoutIsNotRetried(self):
        calls = []

        def playing_now(query):
            calls.append(query)
            raise utils.web.Error('timed out') from TimeoutError()

        with self.api({'user/rob/playing-now': playing_now}):
            self.assertError('np rob')
        self.assertEqual(len(calls), 1)

    def testWaitsForExhaustedRateLimitWindow(self):
        handlers = {'stats/user/rob/artists': lambda q: FakeResponse(
            stats_payload(('Röyksopp', ROYKSOPP, 4)),
            {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset-In': '2'})}
        plugin = self.irc.getCallback('ListenBrainz')
        with patch.object(plugin, 'sleep') as sleep:
            with self.api(handlers):
                self.assertNotError('topartists rob')
                sleep.assert_not_called()
                self.assertNotError('topartists rob')
        self.assertEqual(sleep.call_count, 1)

    def testNowPlayingResolvesRegisteredChannelNick(self):
        self.add_channel_user('#test', 'Alice', 'alice_lb')
        self.add_channel_user('#test', 'Bob')
        handlers = {
            'user/alice_lb/playing-now': lambda q: listens_payload(
                listen(artist='Mapped', track='Track')),
            'user/Bob/playing-now': lambda q: listens_payload(
                listen(artist='Raw', track='Track')),
        }
        with self.api(handlers):
            self.assertResponse('@np Alice', 'test: Mapped — Track',
                                to='#test')
            self.assertResponse('@np Bob', 'test: Raw — Track',
                                to='#test')

    def testNowPlayingSurvivesTagErrors(self):
        def broken(query):
            raise utils.web.Error('timed out')
        handlers = {
            'user/rob/playing-now': lambda q: listens_payload(
                listen(mbids=[ROYKSOPP])),
            'metadata/artist/': broken,
        }
        with self.api(handlers):
            self.assertResponse('np rob', 'Röyksopp — Some Resolve')

    def testApiErrorsReachIrc(self):
        def missing(query):
            raise http_error(404, {'code': 404,
                                   'error': 'Cannot find user: nobody'})

        def down(query):
            raise utils.web.Error('timed out')

        with self.api({'user/nobody/playing-now': missing}):
            msg = self.assertError('np nobody')
        self.assertIn('ListenBrainz error: Cannot find user: nobody',
                      msg.args[1])

        with self.api({'user/rob/playing-now': down}):
            msg = self.assertError('np rob')
        self.assertIn('ListenBrainz is not responding', msg.args[1])

    def testTopartists(self):
        self.irc.getCallback('ListenBrainz').db.set(self.prefix, 'me_lb')
        self.add_channel_user('#test', 'Alice', 'alice_lb')

        def stats(query):
            return stats_payload(('Wax Tailor', WAX_TAILOR, 9),
                                 ('Röyksopp', ROYKSOPP, 4))
        handlers = {'stats/user/me_lb/artists': stats,
                    'stats/user/alice_lb/artists': stats}
        with self.api(handlers):
            self.assertResponse(
                'topartists',
                "test's top artists for the last 6 months are: "
                "\x02Wax Tailor\x02 [9], \x02Röyksopp\x02 [4]")
            self.assertResponse(
                '@topartists week Alice',
                "test: Alice's top artists for the last week are: "
                "\x02Wax Tailor\x02 [9], \x02Röyksopp\x02 [4]",
                to='#test')
        self.assertEqual(self.requests[0][1]['range'], ['half_yearly'])
        self.assertEqual(self.requests[1][1]['range'], ['week'])

    def testTopartistsWithoutStats(self):
        with self.api({'stats/user/rob/artists': lambda q: None}):
            self.assertResponse(
                'topartists rob this_month',
                'No ListenBrainz stats for rob this month yet.')

    def testToptags(self):
        handlers = {
            'stats/user/rob/artists': lambda q: stats_payload(
                ('Wax Tailor', WAX_TAILOR, 9), ('Röyksopp', ROYKSOPP, 4)),
            'metadata/artist/': lambda q: [
                artist_tags(WAX_TAILOR, ('trip hop', 3), ('hip hop', 1)),
                artist_tags(ROYKSOPP, ('Trip Hop', 2), ('seen live', 5)),
            ],
        }
        with self.api(handlers):
            self.assertResponse(
                'toptags rob',
                "rob's top tags for the last 6 months are: "
                "Trip Hop [2], Hip Hop [1]")
        self.assertEqual(self.requests[1][1]['artist_mbids'],
                         [WAX_TAILOR + ',' + ROYKSOPP])

    def testWhoPlaying(self):
        self.add_channel_user('#test', 'Alice', 'alice_lb')
        self.add_channel_user('#test', 'Idle', 'idle_lb')
        self.irc.state.channels['#test'].addUser('Ghost')
        handlers = {
            'user/alice_lb/playing-now': lambda q: listens_payload(
                listen(artist='Artist', track='Track')),
            'user/idle_lb/playing-now': lambda q: listens_payload(),
        }
        with self.api(handlers):
            self.assertResponse('@wp', 'A⁣lice: Artist — Track',
                                to='#test')

    def testYoutubePermanentErrorDisablesLookups(self):
        conf.supybot.plugins.ListenBrainz.fetchYouTubeLink.setValue(True)
        conf.supybot.plugins.ListenBrainz.youtubeApiKey.setValue('bad-key')
        counter = {'execute': 0}
        error = HttpError(
            FakeHttpResponse(
                reason='The provided API key has an IP address restriction.'),
            b'{"error": {"status": "PERMISSION_DENIED"}}')
        handlers = {'user/rob/playing-now': lambda q: listens_payload(
            listen(artist='Artist', track='Track'))}
        with patch('ListenBrainz.plugin.build',
                   return_value=FailingYouTube(counter, error)):
            with self.api(handlers):
                self.assertResponse('np rob', 'Artist — Track')
                self.assertResponse('np rob', 'Artist — Track')
        self.assertEqual(counter['execute'], 1)

    def testYoutubeTransientErrorKeepsLookups(self):
        conf.supybot.plugins.ListenBrainz.fetchYouTubeLink.setValue(True)
        conf.supybot.plugins.ListenBrainz.youtubeApiKey.setValue('key')
        counter = {'execute': 0}
        error = HttpError(
            FakeHttpResponse(status=503, reason='Service Unavailable'),
            b'{"error": {"status": "UNAVAILABLE"}}')
        handlers = {'user/rob/playing-now': lambda q: listens_payload(
            listen(artist='Artist', track='Track'))}
        with patch('ListenBrainz.plugin.build',
                   return_value=FailingYouTube(counter, error)):
            with self.api(handlers):
                self.assertResponse('np rob', 'Artist — Track')
                self.assertResponse('np rob', 'Artist — Track')
        self.assertEqual(counter['execute'], 2)

    def testYoutubeWithoutKeyDoesNotBreakNowPlaying(self):
        conf.supybot.plugins.ListenBrainz.fetchYouTubeLink.setValue(True)
        handlers = {'user/rob/playing-now': lambda q: listens_payload(
            listen(artist='Artist', track='Track'))}
        with self.api(handlers):
            self.assertResponse('np rob', 'Artist — Track')


# vim:set shiftwidth=4 tabstop=4 expandtab textwidth=79:
