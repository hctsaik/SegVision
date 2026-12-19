# Data plane encoding (protocol 1.1)

- Asset tokens are unguessable, opaque, and MUST NOT embed filesystem paths.
- Tokens bind `session_id` or dataset identity, `revision` (0 for viewer assets), `kind`, and an expiry.
- `kind` is one of `source_image`, `thumbnail`, `mask`.
- Display and commit-preview masks SHALL be PNG with pixel values `{0,255}`.
- Snapshot assets `disagreement_mask` and `crop_edge_risk_mask` are optional mask tokens at `crop_rect_full` resolution. They are derived from the candidates in that snapshot. Disagreement covers the union minus intersection of two or three candidates. Crop-edge risk covers foreground on the one-pixel boundary of the work crop. An empty layer is represented by `null`.
- Source images remain PNG, JPEG, or WebP as stored.
- `Content-Type` on `assets.get` MUST be the concrete media type.
- Control JSON MUST NOT contain images, masks, embeddings, logits, or dense integer rasters.
- Shared memory is out of scope for 1.0.
