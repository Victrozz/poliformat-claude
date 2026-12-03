# PoliformaT for Claude

Ask Claude about your UPV courses in plain words: *what's due this week?*, *any new
avisos in BDA?*, *summarize the lab 3 PDF*, *when are my exams?*, *how did I do in the
last quiz?*, *hand in this file for lab 2*. Claude answers in a second or two from a copy
of your PoliformaT that it keeps up to date.

## Install (about 2 minutes)

You need the **Claude desktop app** (Windows or Mac): [claude.ai/download](https://claude.ai/download).

1. **[Download poliformat.mcpb](https://github.com/Victrozz/poliformat-claude/releases/latest/download/poliformat.mcpb)**
2. In Claude Desktop open **Settings → Desktop app → Extensions**, click
   **Advanced settings → Install extension…** and pick the file you downloaded.
   (Double-clicking the file also works on some installs.)
3. Fill in the form: your **UPV user** (DNI/NIE without the letter, or your UPV user),
   your **PIN**, and a folder for your course files (default: *Documents/PoliformaT*).
4. Make sure the extension is **on**, open a new chat and say
   **"check my PoliformaT setup"**. The first time takes ~20 seconds; then Claude
   shows you what you can ask.

Claude Desktop downloads everything else it needs (Python and libraries) by itself.

## Privacy and safety

- Everything runs on your computer. The extension only talks to `poliformat.upv.es` /
  `cas.upv.es`; nothing is sent anywhere else.
- Your PIN is stored by Claude Desktop in your computer's keychain. Never paste it in a chat.
- Course data and downloaded files stay in the folder you chose.
- Handing in is always two steps: a preview (nothing is sent), then the real submission
  only after you say so explicitly. You can also just save a draft.

## Notes

- Works in the Claude desktop app (chat and Code). Not in the phone app or claude.ai in a browser.
- Data refreshes on its own when it's a few hours old; say *"check PoliformaT now"* for a fresh look.
- Unofficial; not affiliated with UPV. Use it with your own account only.

Source: this repo (`poli/` is the PoliformaT client, `poli/mcp_server.py` the tools Claude uses).
