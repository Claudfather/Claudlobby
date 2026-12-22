Moved the two-sender pane check into the Python transport tests. A private tmux receiver checks the exact submitted bytes, and a refused send can no longer pass as evidence of mixed input.
