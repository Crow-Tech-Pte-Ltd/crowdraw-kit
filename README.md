# crowdraw-kit

Ask an AI assistant for artwork you can edit in CrowDraw. The assistant runs one Python file in its own sandbox and gives you a layered `.crowdraw` file. The kit runs locally with Python 3.9+ and uses the standard library. NumPy is optional.

## Make artwork

| Tool | Quick start |
| --- | --- |
| ChatGPT | Attach [crowdraw.py](crowdraw.py) and [SCENE.md](SCENE.md) in a chat with data analysis. Use [CrowDraw Studio](gpt/) to configure a custom GPT where GPT creation is available. |
| Claude | Upload [the skill ZIP](dist/crowdraw-skill.zip) under Customize › Skills. Enable code execution and ask for a layered CrowDraw artwork. Rebuild the ZIP with `./scripts/package-skill.sh`. |
| Claude Code | Run `/plugin marketplace add Crow-Tech-Pte-Ltd/crowdraw-kit`, then `/plugin install crowdraw@crowdraw-kit` and `/reload-plugins`. Use `/crowdraw:crowdraw` with your art brief. |
| Python | Run `python3 crowdraw.py scene.json -o Art.crowdraw --preview Art.png`. Or call `from crowdraw import build` and `build(scene, "Art.crowdraw", preview="Art.png")`. |

Try asking for a retro coastal sunset with separate layers for the sky, mountains, water, and reflections. [Scene reference](SCENE.md)

Open the downloaded file in CrowDraw on iPad or iPhone using **Files › Share › CrowDraw**, or AirDrop it to your device. Vector objects are editable in CrowDraw 1.6 or later. [App Store](https://apps.apple.com/app/id6833535927)

## Examples

| Astral Dial | Copper Herbarium | Vermilion Tide |
| --- | --- | --- |
| [![Astral Dial](examples/astral-dial.png)](examples/astral-dial.crowdraw) | [![Copper Herbarium](examples/copper-herbarium.png)](examples/copper-herbarium.crowdraw) | [![Vermilion Tide](examples/vermilion-tide.png)](examples/vermilion-tide.crowdraw) |
| [Scene](examples/astral-dial.json) | [Scene](examples/copper-herbarium.json) | [Scene](examples/vermilion-tide.json) |

Keep `print-grain.png` beside the example JSON files when rebuilding.

Run `python3 -m unittest discover -s tests`. For viewer parity, point `CROWDRAW_VIEWER_REPO` to a crow.sg viewer checkout with its dependencies installed, then run `bun test tests/viewer.test.mjs`.

[MIT License](LICENSE)
