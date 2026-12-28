# The start of the Manager's AppImage

`runtime-x86_64` is the program that unpacks and starts an AppImage. It is built
by the [type2-runtime](https://github.com/AppImage/type2-runtime) project (MIT
licence), here from its commit `fedfad51acc2860b2916a1eef32ba4a500ff31ef` of 19
October 2026. The project publishes it only as `continuous`, which is replaced
with every build, so the file is kept here.
`scripts/appimage_utils.py` holds its SHA-256 and refuses any other content.

To renew it, take a dated release that is newer than September 2026, replace the
file and the SHA-256, and start the AppImage on a computer without FUSE too.
