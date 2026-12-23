# Changelog

## 0.1.1

- Fixed: the app would not install, stopping with "Invalid model download". The speaker model's file had been replaced at its download source, so it no longer matched the expected checksum.
- The models now come from a fixed version, with a second source if the first is unavailable. Every download is still checked before it is used.
- Saved voice profiles carry on working. Nobody needs to record their voice again.

## 0.1.0

- First release.
