ListenBrainz for Limnoria
=========================

Shows what people are listening to on [ListenBrainz](https://listenbrainz.org),
using its public API (https://listenbrainz.readthedocs.io/en/latest/users/api/).

Commands: `np`, `wp`, `set`, `topartists`, `toptags`.

### Setup

No API key is needed. The optional settings are:

- `plugins.ListenBrainz.contact`: the email or URL sent in the User-Agent
  header, as ListenBrainz asks API clients to identify themselves.
  Defaults to this repository's URL.
- `plugins.ListenBrainz.token`: a ListenBrainz user token from
  https://listenbrainz.org/settings/. It raises the rate limit and lets
  `np` look up artist tags for listens that have no MusicBrainz IDs.
- `plugins.ListenBrainz.fetchYouTubeLink` (per channel) and
  `plugins.ListenBrainz.youtubeApiKey`: when both are set, `np` adds a
  YouTube search link.

If the LastFM plugin is also loaded, both define the same command names.
Call them as `listenbrainz np`, or set
`supybot.commands.defaultPlugins.<command>` to pick one.

### Usage

Setting your ListenBrainz user:
```
<user> @set rob
<bishop> you are now https://listenbrainz.org/user/rob/
```

Showing the current track, or the last listen with its age:
```
<user> @np rob
<bishop> Röyksopp — Some Resolve — electronic, downtempo, electronica, synth-pop, trip hop — 9 months ago — 310x
```
In a channel, `np <nick>` uses the saved ListenBrainz user of a registered
channel nick; otherwise `<nick>` is used as a ListenBrainz user name. Tags
are the most voted MusicBrainz tags of the first credited artist. When the
listen has a source URL (e.g. Spotify), it is shown unless a YouTube link
was found.
The trailing count is the user's all-time listen count for the artist,
shown when the artist is in their top 1000 artists.

Showing who in the channel is playing something right now:
```
<user> @wp
<bishop> A⁣lice: Röyksopp — Some Resolve
```

Showing top artists or tags:
```
<user> @topartists rob all_time
<bishop> rob's top artists since forever are: Wax Tailor [4298], Röyksopp [4249], ...
<user> @toptags all_time rob
<bishop> rob's top tags since forever are: Electronic [8], Downtempo [7], ...
```
Ranges: `week`, `month`, `quarter`, `half_yearly` (default), `year`,
`all_time`, `this_week`, `this_month`, `this_year`. The user and range may
be given in either order. ListenBrainz computes statistics periodically,
so a fresh account or a quiet range may have none yet.

### Rate limiting

The API allows a fixed number of requests per window (30 at the time of
writing), per IP or per token. The plugin reads the `X-RateLimit-*` headers:
when a window is used up, the next request waits for it to reset (at most
10 seconds), and a request refused with HTTP 429 is retried once after the
reset.

### Differences from the LastFM plugin

- There is no per-track play count: ListenBrainz has no endpoint for it.
- The user database is separate (`data/ListenBrainz.db`), so users need to
  run `set` again.

### Tests

```
uv run scripts/test-plugin ListenBrainz
```
