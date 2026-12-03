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


import json
import logging
import pickle
import ssl
import threading
import time
from collections import Counter
from datetime import datetime
from urllib import error as urlerror, parse

import humanize
from apiclient.discovery import build
from apiclient.errors import HttpError

from supybot import callbacks, conf, ircdb, ircutils, log, utils, world
from supybot.commands import *
from supybot.i18n import PluginInternationalization


_ = PluginInternationalization('ListenBrainz')

logging.getLogger('googleapiclient.discovery_cache').setLevel(logging.ERROR)

API_URL = 'https://api.listenbrainz.org/1/'
USER_AGENT = 'bishop-plugins-ListenBrainz/%s ( %s )'
REQUEST_TIMEOUT = 10
NP_TAG_LIMIT = 5
# Longest wait for the API rate limit window to reset before a request.
MAX_RATE_LIMIT_WAIT = 10
TOP_LIMIT = 10
# Size of the all-time top artists list searched for the np artist count,
# and how long it is kept per user. Stats are recomputed rarely, and
# refetching the list on every np trips the API's bot protection.
ARTIST_COUNT_LIMIT = 1000
ARTIST_COUNT_TTL = 24 * 3600
# Bytes of an unparsable response body to log.
BODY_LOG_LIMIT = 300
# Retries, and the wait before each, for a response that is not JSON:
# the API's gateway intermittently answers with a "Verifying your
# browser" page, and an immediate retry gets the same page.
INVALID_RESPONSE_RETRIES = 2
INVALID_RESPONSE_WAIT = 2
DEFAULT_RANGE = 'half_yearly'
RANGE_LABELS = {
    'week': 'for the last week',
    'month': 'for the last month',
    'quarter': 'for the last quarter',
    'half_yearly': 'for the last 6 months',
    'year': 'for the last year',
    'all_time': 'since forever',
    'this_week': 'this week',
    'this_month': 'this month',
    'this_year': 'this year',
}


class ListenBrainzDB():
    """
    Maps bot users to ListenBrainz user names.

    Users are stored by their bot account first, falling back to their
    ident@host if they are not logged in.
    """

    def __init__(self, filename):
        """
        Loads the existing database, creating a new one in memory if none
        exists. A database that cannot be read is never overwritten.
        """
        self.filename = filename
        self.flush_enabled = True
        self.db = {}
        try:
            with open(self.filename, 'rb') as f:
                db = pickle.load(f)
            if not isinstance(db, dict):
                raise ValueError("database did not contain a dict")
            self.db = db
        except FileNotFoundError:
            log.debug('ListenBrainz: database does not exist yet, '
                      'creating a new one')
        except (EOFError, pickle.PickleError, AttributeError, TypeError,
                ValueError, OSError) as e:
            self.flush_enabled = False
            log.warning('ListenBrainz: unable to load database %s; keeping '
                        'it untouched: %s', self.filename, e)

    def flush(self):
        """Exports the database to a file."""
        if not self.flush_enabled:
            return
        try:
            with open(self.filename, 'wb') as f:
                pickle.dump(self.db, f, 2)
        except Exception as e:
            log.warning('ListenBrainz: unable to write database: %s', e)

    def key(self, prefix):
        try:
            return ircdb.users.getUser(prefix).name
        except KeyError:
            return prefix.split('!', 1)[1]

    def set(self, prefix, user):
        """Sets a ListenBrainz user name given the caller's prefix."""
        self.db[self.key(prefix)] = user

    def get(self, prefix):
        """Gets a ListenBrainz user name given the caller's prefix."""
        return self.db.get(self.key(prefix))


class ListenBrainz(callbacks.Plugin):
    """Shows what people are listening to on ListenBrainz"""
    threaded = True

    def __init__(self, irc):
        super().__init__(irc)
        self.db = ListenBrainzDB(
            conf.supybot.directories.data.dirize('ListenBrainz.db'))
        world.flushers.append(self.db.flush)
        self.youtube = None
        self.youtube_api_key = None
        self.youtube_disabled_api_key = None
        self.lock = threading.Lock()
        self.rate_remaining = None
        self.rate_reset_at = 0
        self.artist_counts = {}

    def die(self):
        world.flushers.remove(self.db.flush)
        self.db.flush()
        super().die()

    # ListenBrainz API

    def api_request(self, irc, path, quiet=False, **params):
        url = API_URL + path
        if params:
            url += '?' + parse.urlencode(params)
        headers = {
            'User-Agent': USER_AGENT % (
                self.version(), self.registryValue('contact')),
        }
        token = self.registryValue('token')
        if token:
            headers['Authorization'] = 'Token ' + token
        self.log.debug('ListenBrainz: GET %s', url)

        for attempt in range(INVALID_RESPONSE_RETRIES + 1):
            try:
                raw = self.fetch_retrying(url, headers, path)
            except utils.web.Error as e:
                api_error = self.http_error_message(e)
                if api_error:
                    return self.api_error(
                        irc, path, 'ListenBrainz error: %s' % api_error, e,
                        quiet)
                return self.api_error(
                    irc, path, 'ListenBrainz is not responding right now. '
                    'Try again later.', e, quiet)

            if not raw.strip():
                # 204 No Content: e.g. statistics not calculated yet.
                return {}
            try:
                data = json.loads(raw.decode('utf-8'))
                break
            except ValueError as e:
                if attempt < INVALID_RESPONSE_RETRIES:
                    self.log.info('ListenBrainz: retrying %s after an '
                                  'invalid response: %r', path,
                                  raw[:BODY_LOG_LIMIT])
                    self.sleep(INVALID_RESPONSE_WAIT)
                    continue
                self.log.warning('ListenBrainz: invalid response body from '
                                 '%s: %r', path, raw[:BODY_LOG_LIMIT])
                return self.api_error(
                    irc, path, 'ListenBrainz returned an invalid response. '
                    'Try again later.', e, quiet)

        if isinstance(data, dict) and data.get('error'):
            return self.api_error(
                irc, path, 'ListenBrainz error: %s' % data['error'], None,
                quiet)
        return data

    def fetch_retrying(self, url, headers, path):
        """fetch, retried once after HTTP 429 (once the rate limit window
        has reset) or a dropped connection."""
        try:
            return self.fetch(url, headers)
        except utils.web.Error as e:
            if getattr(e.__cause__, 'code', None) == 429:
                self.log.warning('ListenBrainz: rate limited on %s', path)
                self.update_rate_limit(e.__cause__.headers)
            elif self.is_dropped_connection(e):
                self.log.info('ListenBrainz: retrying %s after: %s', path, e)
            else:
                raise
        return self.fetch(url, headers)

    def fetch(self, url, headers):
        """GETs url, first waiting for the rate limit window to reset if
        the previous response said no request was left in it."""
        with self.lock:
            wait = 0
            if self.rate_remaining is not None and self.rate_remaining <= 0:
                wait = min(self.rate_reset_at - time.monotonic(),
                           MAX_RATE_LIMIT_WAIT)
        if wait > 0:
            self.sleep(wait)

        fd = utils.web.getUrlFd(url, headers=headers,
                                timeout=REQUEST_TIMEOUT)
        try:
            self.update_rate_limit(fd.headers)
            return fd.read()
        except OSError as e:  # e.g. a timeout while reading the body
            raise utils.web.Error(str(e)) from e
        finally:
            fd.close()

    def is_dropped_connection(self, error):
        """True when the connection was reset or cut mid-handshake, which
        a fresh connection usually fixes. Timeouts are not retried, so a
        stalled API does not hold the command up twice as long."""
        cause = error.__cause__
        if isinstance(cause, urlerror.URLError) and not isinstance(
                cause, urlerror.HTTPError):
            cause = cause.reason
        return isinstance(cause, (ConnectionError, ssl.SSLError))

    def sleep(self, seconds):
        time.sleep(seconds)

    def update_rate_limit(self, headers):
        try:
            remaining = int(headers.get('X-RateLimit-Remaining'))
            reset_in = float(headers.get('X-RateLimit-Reset-In'))
        except (AttributeError, TypeError, ValueError):
            return
        with self.lock:
            self.rate_remaining = remaining
            self.rate_reset_at = time.monotonic() + reset_in

    def version(self):
        from . import __version__
        return __version__

    def http_error_message(self, error):
        cause = error.__cause__
        if not hasattr(cause, 'code') or not hasattr(cause, 'read'):
            return None
        try:
            body = json.loads(cause.read().decode('utf-8'))
            return str(body['error'])
        except Exception:
            return 'HTTP %s' % cause.code

    def api_error(self, irc, path, message, exception=None, quiet=False):
        self.log.warning('ListenBrainz: %s failed: %s', path,
                         exception if exception is not None else message)
        if quiet:
            return None
        irc.error(message, Raise=True)

    def malformed_response(self, irc, path, quiet=False):
        return self.api_error(
            irc, path, 'ListenBrainz returned an unexpected response. '
            'Try again later.', None, quiet)

    def user_path(self, user, endpoint):
        return 'user/%s/%s' % (parse.quote(user, safe=''), endpoint)

    def first_listen(self, irc, user, endpoint, quiet=False, **params):
        path = self.user_path(user, endpoint)
        data = self.api_request(irc, path, quiet=quiet, **params)
        if data is None:
            return None
        try:
            listens = data['payload']['listens']
            if not listens:
                return None
            metadata = listens[0]['track_metadata']
            if not isinstance(metadata, dict):
                raise TypeError('track_metadata is not an object')
        except (KeyError, TypeError, IndexError):
            return self.malformed_response(irc, path, quiet)
        return listens[0]

    def artist_mbids(self, irc, metadata):
        for source in ('mbid_mapping', 'additional_info'):
            mbids = (metadata.get(source) or {}).get('artist_mbids')
            if isinstance(mbids, list):
                mbids = [m for m in mbids if isinstance(m, str) and m]
                if mbids:
                    return mbids

        if not self.registryValue('token'):
            return []
        data = self.api_request(
            irc, 'metadata/lookup/', quiet=True,
            artist_name=metadata.get('artist_name', ''),
            recording_name=metadata.get('track_name', ''))
        mbids = data.get('artist_mbids') if isinstance(data, dict) else None
        if not isinstance(mbids, list):
            return []
        return [m for m in mbids if isinstance(m, str) and m]

    def artist_tags(self, irc, mbids, limit):
        """Returns {artist_mbid: [tag, ...]}, most voted tags first."""
        if not mbids:
            return {}
        data = self.api_request(
            irc, 'metadata/artist/', quiet=True,
            artist_mbids=','.join(mbids), inc='tag')
        if not isinstance(data, list):
            return {}

        tags = {}
        for artist in data:
            try:
                entries = artist['tag']['artist']
                mbid = artist['artist_mbid']
            except (KeyError, TypeError):
                continue
            entries = [e for e in entries
                       if isinstance(e, dict) and e.get('tag')
                       and e['tag'].lower() != 'seen live']
            entries.sort(key=lambda e: -int(e.get('count') or 0))
            tags[mbid] = [e['tag'] for e in entries[:limit]]
        return tags

    def get_topartists(self, irc, user, stats_range):
        path = 'stats/user/%s/artists' % parse.quote(user, safe='')
        data = self.api_request(irc, path, count=TOP_LIMIT,
                                range=stats_range)
        if not data:
            return []
        try:
            artists = data['payload']['artists']
        except (KeyError, TypeError):
            self.malformed_response(irc, path)
        return [a for a in artists
                if isinstance(a, dict) and a.get('artist_name')
                and a.get('listen_count') is not None]

    def artist_listen_count(self, irc, user, artist, mbid):
        """Returns the user's all-time listen count for the artist, or
        None if the artist is outside their top artists."""
        cached = self.artist_counts.get(user)
        if cached is None or time.monotonic() - cached[0] > ARTIST_COUNT_TTL:
            path = 'stats/user/%s/artists' % parse.quote(user, safe='')
            data = self.api_request(irc, path, quiet=True,
                                    count=ARTIST_COUNT_LIMIT,
                                    range='all_time')
            if data is None:
                return None
            # An empty response (HTTP 204) means no stats yet.
            try:
                artists = data['payload']['artists'] if data else []
            except (KeyError, TypeError):
                return None
            cached = (time.monotonic(), artists)
            self.artist_counts[user] = cached
        artists = cached[1]

        name = artist.casefold()
        for entry in artists:
            if not isinstance(entry, dict):
                continue
            if ((mbid and entry.get('artist_mbid') == mbid)
                    or str(entry.get('artist_name')).casefold() == name):
                return entry.get('listen_count')
        return None

    # YouTube

    def get_youtube_client(self):
        youtubeApiKey = self.registryValue('youtubeApiKey')
        if not youtubeApiKey:
            self.disable_youtube(
                youtubeApiKey,
                'fetchYouTubeLink is enabled but youtubeApiKey is not set')
            return None

        if self.youtube_disabled_api_key == youtubeApiKey:
            return None

        if self.youtube is None or self.youtube_api_key != youtubeApiKey:
            try:
                self.youtube = build(
                    'youtube', 'v3', developerKey=youtubeApiKey,
                    cache_discovery=False)
                self.youtube_api_key = youtubeApiKey
                self.youtube_disabled_api_key = None
            except Exception as e:
                self.disable_youtube(
                    youtubeApiKey,
                    'unable to initialize YouTube API client: %s' % e)
        return self.youtube

    def disable_youtube(self, api_key, reason):
        if self.youtube_disabled_api_key != api_key:
            self.log.warning(
                'ListenBrainz: disabling YouTube links for current API '
                'key: %s', reason)
        self.youtube = None
        self.youtube_api_key = None
        self.youtube_disabled_api_key = api_key

    def youtube_http_error(self, error):
        status = getattr(error.resp, 'status', 'unknown')
        reason = getattr(error, 'reason', None)
        if reason is None:
            reason = getattr(error.resp, 'reason', None)
        if reason is None:
            reason = 'HTTP error'
        return 'HTTP %s: %s' % (status, reason)

    def is_permanent_youtube_error(self, error):
        status = getattr(error.resp, 'status', None)
        if status in (400, 401):
            return True
        if status != 403:
            return False

        error_text = self.youtube_http_error(error).lower()
        content = getattr(error, 'content', b'')
        if isinstance(content, bytes):
            content = content.decode('utf-8', 'replace')
        error_text += ' ' + str(content).lower()

        permanent_markers = (
            'api key not valid',
            'api key has an ip address restriction',
            'api key has referer restrictions',
            'accessnotconfigured',
            'api has not been used',
        )
        return any_marker(permanent_markers, error_text)

    def get_youtube_link(self, artist, track):
        youtube = self.get_youtube_client()
        if youtube is None:
            return ''
        youtubeApiKey = self.youtube_api_key

        try:
            search_response = youtube.search().list(
                q=f'{artist} {track}',
                part='id',
                maxResults=5,
                type='video'
            # Retries cover the cached client's idle connection having been
            # closed (BrokenPipeError on the next search).
            ).execute(num_retries=1)
        except HttpError as e:
            error = self.youtube_http_error(e)
            if self.is_permanent_youtube_error(e):
                self.disable_youtube(youtubeApiKey,
                                     'YouTube API error %s' % error)
            else:
                self.log.warning('ListenBrainz: YouTube API error %s', error)
            return ''
        except Exception as e:
            self.log.warning('ListenBrainz: YouTube API error: %s', e)
            return ''

        for item in search_response.get('items', []):
            id_info = item.get('id', {})
            if id_info.get('kind') == 'youtube#video' and 'videoId' in id_info:
                return f"https://youtu.be/{id_info['videoId']}"
        return ''

    # User resolution

    def resolve_channel_user(self, irc, channel, nick):
        """Returns (channel nick, ListenBrainz user) for a registered nick
        in the channel, or None."""
        if not irc.isChannel(channel):
            return None
        try:
            state = irc.state.channels[channel]
        except KeyError:
            return None

        for candidate in state.users:
            if ircutils.strEqual(candidate, nick):
                break
        else:
            return None

        try:
            hostmask = irc.state.nickToHostmask(candidate)
        except KeyError:
            return None

        user = self.db.get(hostmask)
        if not user:
            return None
        return candidate, user

    def resolve_display_user(self, irc, msg, user):
        """Returns (display name, ListenBrainz user)."""
        if user is None:
            user = self.db.get(msg.prefix)
            if not user:
                irc.error(_('set your ListenBrainz user first with: '
                            'set <user>'), Raise=True)
            return msg.nick, user

        resolved = self.resolve_channel_user(irc, msg.args[0], user)
        if resolved is not None:
            return resolved
        return user, user

    def parse_user_range(self, irc, tokens):
        if len(tokens) > 2:
            irc.error('Usage: [<nick|ListenBrainz user>] [<range>]',
                      Raise=True)

        user = None
        stats_range = None
        for token in tokens:
            normalized = token.lower()
            if normalized in RANGE_LABELS:
                if stats_range is not None:
                    irc.error('Only one range may be given.', Raise=True)
                stats_range = normalized
            else:
                if user is not None:
                    irc.error('Only one ListenBrainz user may be given.',
                              Raise=True)
                user = token
        return user, stats_range or DEFAULT_RANGE

    # Commands

    @wrap([optional('something')])
    def np(self, irc, msg, args, user):
        """[<user>]

        Announces the track <user> is playing, or their last listen. If
        <user> is a registered nick in the current channel, uses that
        nick's ListenBrainz user; otherwise <user> is a ListenBrainz user
        name. Defaults to your own ListenBrainz user.
        """
        _nick, user = self.resolve_display_user(irc, msg, user)

        listen = self.first_listen(irc, user, 'playing-now')
        if listen is None:
            listen = self.first_listen(irc, user, 'listens', count=1)
        if listen is None:
            irc.error("%s doesn't seem to have listened to anything." % user,
                      Raise=True)

        metadata = listen['track_metadata']
        artist = str(metadata.get('artist_name') or '').strip()
        track = str(metadata.get('track_name') or '').strip()
        if not artist or not track:
            self.malformed_response(irc, self.user_path(user, 'listens'))

        mbids = self.artist_mbids(irc, metadata)
        tags = self.artist_tags(irc, mbids[:1], NP_TAG_LIMIT)
        tag_list = ', '.join(tags.get(mbids[0], [])) if mbids else ''
        count = self.artist_listen_count(
            irc, user, artist, mbids[0] if mbids else None)

        link = ''
        if self.registryValue('fetchYouTubeLink', msg.channel, irc.network):
            link = self.get_youtube_link(artist, track)
        if not link:
            link = (metadata.get('additional_info') or {}).get(
                'origin_url') or ''

        ago = ''
        listened_at = listen.get('listened_at')
        if isinstance(listened_at, int):
            ago = humanize.naturaltime(
                datetime.now() - datetime.fromtimestamp(listened_at))

        plays = '%sx' % count if count is not None else ''
        response = [artist, track, tag_list, link, ago, plays]
        irc.reply(utils.str.normalizeWhitespace(
            ' — '.join(filter(None, response))))

    @wrap(['inChannel'])
    def wp(self, irc, msg, args, channel):
        """[<channel>]

        Announces the tracks registered users in the channel are playing.
        """
        wp_data = []
        for nick in list(irc.state.channels[channel].users):
            resolved = self.resolve_channel_user(irc, channel, nick)
            if resolved is None:
                continue
            listen = self.first_listen(irc, resolved[1], 'playing-now',
                                       quiet=True)
            if listen is None:
                continue
            metadata = listen['track_metadata']
            artist = str(metadata.get('artist_name') or '').strip()
            track = str(metadata.get('track_name') or '').strip()
            if not artist or not track:
                continue
            nickquiet = nick[0] + '⁣' + nick[1:]
            wp_data.append({'nick': nickquiet, 'artist': artist,
                            'track': track})

        if not wp_data:
            irc.reply('No one is playing anything right now.',
                      prefixNick=False)
            return

        for item in wp_data:
            irc.reply(f"{item['nick']}: {item['artist']} — {item['track']}",
                      prefixNick=False)

    @wrap(['something'])
    def set(self, irc, msg, args, user):
        """<user>

        Sets your ListenBrainz user name.
        """
        self.db.set(msg.prefix, user)
        irc.reply('you are now https://listenbrainz.org/user/%s/'
                  % parse.quote(user, safe=''))

    @wrap([any('something')])
    def topartists(self, irc, msg, args, query):
        """[<nick|user>] [<range>]

        Reports the top 10 artists for you or the given user. Range: week,
        month, quarter, half_yearly, year, all_time, this_week, this_month,
        this_year (default: half_yearly). The user and range may be given
        in either order.
        """
        user, stats_range = self.parse_user_range(irc, query)
        nick, user = self.resolve_display_user(irc, msg, user)
        label = RANGE_LABELS[stats_range]
        artists = self.get_topartists(irc, user, stats_range)
        if not artists:
            irc.reply('No ListenBrainz stats for %s %s yet.' % (nick, label))
            return

        items = ['%s [%s]' % (ircutils.bold(a['artist_name']),
                              a['listen_count']) for a in artists]
        irc.reply("%s's top artists %s are: %s"
                  % (nick, label, ', '.join(items)))

    @wrap([any('something')])
    def toptags(self, irc, msg, args, query):
        """[<nick|user>] [<range>]

        Reports the top 10 tags among the top artists of you or the given
        user. Range: week, month, quarter, half_yearly, year, all_time,
        this_week, this_month, this_year (default: half_yearly). The user
        and range may be given in either order.
        """
        user, stats_range = self.parse_user_range(irc, query)
        nick, user = self.resolve_display_user(irc, msg, user)
        label = RANGE_LABELS[stats_range]
        artists = self.get_topartists(irc, user, stats_range)
        mbids = [a['artist_mbid'] for a in artists if a.get('artist_mbid')]
        tags = self.artist_tags(irc, mbids, NP_TAG_LIMIT)

        tag_counts = Counter(tag.lower() for mbid in mbids
                             for tag in tags.get(mbid, []))
        if not tag_counts:
            irc.reply('No top tags for %s %s.' % (nick, label))
            return

        counts = sorted(tag_counts.items(),
                        key=lambda item: (-item[1], item[0]))
        items = ['%s [%s]' % (tag.title(), count)
                 for tag, count in counts[:TOP_LIMIT]]
        irc.reply("%s's top tags %s are: %s"
                  % (nick, label, ', '.join(items)))


def any_marker(markers, text):
    for marker in markers:
        if marker in text:
            return True
    return False


Class = ListenBrainz


# vim:set shiftwidth=4 tabstop=4 expandtab textwidth=79:
