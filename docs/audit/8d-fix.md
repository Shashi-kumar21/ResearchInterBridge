# 8d-fix: email studio UX follow-ups (QA post-merge review of #54)

Branch `fix/draft-studio-ux`.

* n1: Regenerate asks for confirmation first, and the message says when it
  will also clear an approval. Cancelling does nothing.
* n2: while an edit is unsaved, a `beforeunload` guard warns before the tab
  closes or navigates away. The guard is removed once changes are saved or
  discarded.
* n3: a "Use this version" button in the version history loads an older
  version into the editor. Saving makes it the current version (a new
  version, so the history stays linear).
* n4: flag and evidence list keys include the index, so repeated text never
  collides.

## Five priorities

* **Latency:** no new requests; "Use this version" is local state only.
* **Data structures:** unchanged.
* **Security:** unchanged. The text is still rendered as escaped React text.
* **UX:** no accidental loss of edits or approval, and an easy way back to an
  older wording.
* **Cost:** none.

## Tests

`web/components/draft-studio.test.tsx`: a cancelled and a confirmed
Regenerate, the `beforeunload` guard when clean versus dirty, and loading an
older version then saving it as current.
