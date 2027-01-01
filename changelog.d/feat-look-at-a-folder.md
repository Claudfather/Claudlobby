### Added — Look whether a team could work on a folder you already have

`claudlobby project look FOLDER` says what a folder is, how many files it has, what would stay behind, such as `.env` and `node_modules`, and if it can't be used, why and what to do. It only reads: nothing in the folder changes, and nothing its git settings name is run. It looks for key files by name, so a key written inside another file is not found. Giving the folder to a team is not possible yet.
