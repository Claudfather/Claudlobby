### Fixed — a long message whose end Claude Code folds into a paste placeholder is sent (#3309)

A long message typed into a busy session could stay unsent in the input box. Claude Code folds chunks of text it reads together into a placeholder such as `[Pasted text #1 +1 line]`, and the send, which waits for the end of the message before it presses Enter, missed that placeholder in two cases. In a box taller than its view, with no prompt line in sight, the check (`_pane_box_end` in `lib-common.sh`) accepted only the message's own last characters. A placeholder that ends such a box now counts as the message's end when the text in view before it is this message's. With the prompt line in sight, a placeholder that the box breaks over two rows was not found, because each row was tested alone. The rows are now joined first, both before the Enter and in the check after it.

A box that already holds text still gets nothing typed into it. The look at the box after a send now knows `+1 line` as well as `+N lines`, so a box that holds only a one-line placeholder gets the Enter it waits for.

When a send does withhold its Enter, the answer says so. `message send`, `message reply` and `assignment deliver` used to say the message "was submitted". They now say that it was typed but the send did not submit it, and that the text may sit unsent in the recipient's input box.
