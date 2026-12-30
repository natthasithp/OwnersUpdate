# How the data stays safe

Preconditions verified before the service stops, and the order in which data is moved.

[Back to the main page](../README.md)

## Before anything is stopped

- There is room for the new image, before it is pulled: twice the size of the present one. This is a guess, made without asking the
  registry, because each question counts as a pull there.
- There is room for the copies.
- The way back is open: the compose file can be set to the old image, that image is still here, and every file the service is
  started with still exists.

## How the data stays safe

At every moment there is at least one complete copy that was checked.

1. The backup is written, then read back from the disk and compared with the data's own list: every file by content, with owner,
   rights, times, links and extended attributes. Only then does it count.
2. A roll-back proves that backup again, before anything is moved.
3. The present data is saved as well, the same way.
4. The backup is unpacked **beside** the present data and compared.
5. Only then are the two swapped, by renaming. The result is compared once more, and only then is the replaced data deleted.

Each step is written down before it is done. A roll-back that is cut off by a full disk, a kill or a power cut has either
not touched the data yet, or `ownersupdate continue` goes on where it stopped. The tests kill it before every single rename
and check the data after going on, and after going back.
