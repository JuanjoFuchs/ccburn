# Install and set up ccburn

You are a coding agent, and the person you work for pasted a line asking you to read this page and
follow it. By the end, `ccburn` should run in their terminal and show a chart of their Claude Code
usage limit. Ask them before you change their Claude Code settings.

ccburn is a terminal tool that charts Claude Code usage limits as burn-up charts. It is open source:
https://github.com/JuanjoFuchs/ccburn

## 1. Install it

Pick the first one that fits their machine:

| They have | Run |
|---|---|
| Node.js | `npm install -g ccburn` |
| Python 3.10 or newer | `pip install ccburn` |
| Windows with WinGet | `winget install JuanjoFuchs.ccburn` |

Check it with `ccburn --version`. They need to be logged in to Claude Code.

## 2. Read its contract

```bash
ccburn describe
```

This prints JSON with the path to their `settings.json`, every command, and how the setup works.
Where it disagrees with this page, it is right.

## 3. Connect it to Claude Code

`ccburn describe` explains this under `setup`. ccburn works without it, but the usage API often
returns rate-limit errors, and this step avoids them. In their `settings.json`, put `ccburn collect |`
in front of the existing `statusLine` command. If there is none, set the command to `ccburn collect`.
It passes the data through unchanged, so their status line keeps working. This needs Claude Code
2.1.80 or newer.

**Ask** before you edit the file, then tell them to restart Claude Code.

## 4. Show them the chart

Tell them to open a second terminal and run `ccburn`. It picks the limit their plan reports.
`ccburn weekly` shows the 7-day limit.
