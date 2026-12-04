# vision-inspect-analyze

Analyze a saved inspection offline; no printer I/O.

```sh
3d vision-inspect-analyze /path/to/journal.json --out /path/to/analysis
3d vision-inspect-analyze /path/to/journal.json --out /path/to/metric-analysis --calibration /path/to/camera.yaml
```

Three to eight original views are required. The optional calibration uses the existing
`vision_geometry.CameraModel` YAML format and must match the image resolution exactly.
See [Recoverable camera inspection](vision-inspect.md#offline-image-to-surface-pipeline)
for correspondence, triangulation, output and observability constraints. Output is historical
diagnostic evidence, never current clearance or automatic printer control.

Coordinates are the saved `gcode_move.gcode_position` Z values expected by CameraModel,
not offset physical/toolhead values. Newly captured image paths are absolute. An imported
relative path is resolved against the journal directory, never the caller's working directory.
Journal, image and calibration fingerprints describe the exact buffers that were parsed.
