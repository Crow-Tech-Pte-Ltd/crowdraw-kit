---
name: crowdraw
description: Create editable layered .crowdraw artwork for CrowDraw on iPad or iPhone. Use when asked to generate or revise a drawing, poster, illustration, pattern, or CrowDraw file.
---

# Make a CrowDraw artwork

1. Read [SCENE.md](SCENE.md) for scene syntax and [Composition](COMPOSITION.md) for art direction.
2. Write a scene JSON with named layers and editable vector objects. Keep any PNG assets beside it.
3. Run `python3 "<skill-folder>/crowdraw.py" scene.json -o Art.crowdraw --preview Art.png`. Use Python 3.9+. Resolve the writer path from this skill's directory.
4. Open the preview and inspect the composition. Refine the scene and regenerate until the artwork matches the brief.
5. Return the generated `.crowdraw` as the download, with the preview if useful. Say **Open it in CrowDraw (Files › Share › CrowDraw, or AirDrop).**

Use the original scene JSON when revising your own artwork. Start around 1200–2048 px per side unless the brief needs another size.
