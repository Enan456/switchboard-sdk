# Example personas

One file per directory agent, named `<agent name>.md`. Each is the character half of a telephone
voice agent's prompt: front matter (`name`, `spoken_name`, `extension`, `voice_brief`, `greeting`)
and four sections (`Personality`, `Environment`, `Tone`, `What it knows`). The sync CLI adds the
tool and delegation rules; see `docs/elevenlabs-sync.md`.

`operator.md` is the operator (extension 0). Unlike the others it also routes calls, and the
directory of the other agents is added to its prompt from their files (the first bullet of each
`What it knows`), so it does not repeat the extensions itself.

These three are invented. Write your own.
