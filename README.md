# Original 3d-cli backup archives

The containers listed in `index.json` retain their exact original compressed bytes. Use a standard zstd and tar reader to restore their contents; compare the recorded compressed and decoded SHA256 values first. Each source manifest records original member names, modes, links, sizes, byte hashes, original physical file identity and independent project identity evidence.

Every logical regular member passed the unchanged native project scan before this publication. Scanning the raw tar stream alone is not used as evidence for its logical files. These are partial or orphan worktree archives, so unavailable external Git histories or registrations are not claimed to have been reconstructed. Original source files have not been removed by this publisher.
