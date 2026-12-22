### Changed — one strict JSON reader for five more readers

The owner browser's action body, the owner identity reply, the workspace bootstrap body, the workspace public-key set and the stop record each carried a private copy of the function that refuses a repeated key. They now use the one in `claudlobby/stdio_json.py`, as the stdio commands already do. A repeated key, a bad number, text that is not JSON, bytes that are not UTF-8 and nesting that is too deep are refused with the same error as before in each reader. Nothing else changes.
