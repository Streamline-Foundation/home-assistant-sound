# Fixtures

Every file is written from SOUND's route code (sound-app `origin/dev` at
`84bb9cbc`, version 1.4.67), not captured from a running server. All names,
paths, hashes and keys are made up.

| File | Route | Source |
|---|---|---|
| `health.json` | `GET /health` | `src/server/routes/healthRoutes.ts:207-249` |
| `generation.json` | `GET /api/library/generation` | `src/server/libraryGeneration.ts:153-172` |
| `status.json` | `GET /api/status` | `src/server/routes/systemRoutes.ts:86-104` |
| `scan_status.json` | `GET /scan/status` | `src/server/routes/scanRoutes.ts:141-146` |
| `library_stats.json` | `GET /api/library/stats` | `src/server/routes/api/optimizedLibraryRoutes.ts:37-45` |
| `artists_page_*.json` | `GET /api/library/artists` | `src/server/libraryCacheService.ts:2521-2564` |
| `albums_page_1.json` | `GET /api/library/albums` | `src/server/libraryCacheService.ts:2574-2666` |
| `artist_tracks.json` | `GET /api/library/artists/:artist/tracks` | `optimizedLibraryRoutes.ts:174-190`, rows `:403-420` |
| `album_tracks.json` | `GET /api/library/albums/:albumKey/tracks` | `optimizedLibraryRoutes.ts:195-216` |
| `recently_added.json` | `GET /api/library/recently-added` | `optimizedLibraryRoutes.ts:248-261` |
| `artifacts.json` | `GET /api/v1/tracks/:id/artifacts` | `src/server/routes/api/playbackContractRoutes.ts:531-766` |

Left out on purpose: in `health.json` the objects that helper functions build
(`stats_prewarm`, `library_cache`, `migrations`, `sharpDetail`) are empty,
because their shapes were not read and the integration does not use them. In
`artifacts.json` the `analysis`, `lan`, `waveform`, `loudness` and `preview`
blocks are left out for the same reason.
