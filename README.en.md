# Transcoder — file conversion for Bobi.Studio

*[Version française](README.md)*

Converts video and audio files. Submodule of [bobi.studio](https://github.com/bob-integration/bobistudio), mounted at `plugins/transcoder/`.

## What it does

A persistent job queue: video to video, audio to audio, audio extraction, or audio to video (a title card on a coloured background). Sources come from the node's media volume or from a network folder granted to the project.

The queue survives a container restart. Each job has its own priority; one click unfolds everything known about it: source and output format, flagged deviations, progress, speed relative to real time, log and exact command.

## Presets

| Family | Presets | Container |
| --- | --- | --- |
| MXF delivery | XDCAM HD422 50 Mb/s, AVC-Intra 50 / 100 / 200 | MXF |
| ProRes | Proxy, LT, 422, HQ, 4444 | MOV |
| DNxHD / DNxHR | SQ, HQ, HQX; LB, SQ, HQ, HQX | MOV |
| H.264 / H.265 | Proxy, Standard, HQ, H.265 | MP4 |
| Archive | FFV1 10-bit lossless | MKV |

Normative geometries are enforced: a resolution a format does not allow is refused, with the message.

## Frame rate, scan, colour

Interlace is respected: a conversion that does not need to touch it leaves it alone, and a change of size or frame rate deinterlaces field by field, then reinterlaces. A codec that cannot encode interlace refuses it instead of silently degrading it. Any conversion that repeats or drops frames says so.

Output colorimetry is tagged, and the matrix is converted when going between SD and HD.

## Audio

Tracks kept as 24-bit PCM, one mono track per channel, stereo programme, one polyphonic track or no audio. **EBU R128** normalisation to −23 LUFS, capped at −1 dBTP.

## Media library

An output is a **version** of the source asset, or a **new asset** linked to its original. The Player picks the version that matches its output format on its own. A job run again replaces its output: a version is never duplicated, and no other file is overwritten. A visible file is complete: the output is written aside and only appears once finished.

The Transcoder also makes the media library's **playback proxies**, and their contact sheets.

## Transcode farm

Several transcoders, on several nodes, share a common queue. A job preferably goes to the node that holds the source; elsewhere, the source is read remotely or copied, and the output comes back next to it.

## Watch folders

A watched folder creates a job for each new stable file.

## Macros and external control

Nine actions are exposed to macros and triggers — start a conversion, priority, retry, cancel, purge, concurrent jobs, watch folders — and the queue state can be read in conditions. The farm adds itself as a service.

## Requirements

Media image `bobi-media` on the node.

## Resources

In shared mode, the Transcoder runs at low priority on the common pool and takes what real-time work leaves. In reserved mode, it gets cores of its own. Cores are split between concurrent jobs (1 to 8).

## License

GNU GPL v3 or later — see `LICENSE`.
