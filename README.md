# 3d-cli: fixture recovery evidence

Private preservation of 1 generated Ubuntu test worktrees and their exact source inputs. The approved provenance manifest binds each literal root to the original test generator, index values, working bytes, file modes and symlink strings. Both nonliteral 3D hook inputs are included for that project.

Extract the numbered standard tar.gz payload parts into a new empty directory. Original Git markers are inert files named original-gitfile. Index blob bytes are separately addressable by SHA256. Do not execute archived hooks, configuration or generator code during restoration. Original copied common Git stores remain in place; this archive does not authorize their removal.
