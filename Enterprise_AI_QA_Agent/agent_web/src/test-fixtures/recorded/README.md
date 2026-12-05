# Recorded frontend fixtures

These are fixed inputs for frontend consumer tests. They were captured by the
project's historical test-owned runs at the Git revision in `manifest.json`.
Most files are copied byte for byte. The manifest records each original path,
size and SHA256; the local `.gitattributes` preserves fixture bytes on checkout.
Some recorded files have CRLF endings. The fixture attributes recognize CR as
part of that terminator while retaining Git's three default whitespace checks.

The two PostgreSQL exports use `source_selection` to keep the exact snapshot
already read by `SnapshotTracePanel.test.ts`, including every field inside that
snapshot. Their entries distinguish the full source hash/size from the stored
fixture hash/size. The original table wrapper is retained for the existing test
reader. This avoids copying unrelated database records into consumer fixtures.

Tests import this directory directly so cleaning historical output directories
does not remove their required inputs. Keep the original assertions and data;
changes to a fixture require a new traceable source and updated manifest.

The source payloads retain their original version and evidence fields where
available. Missing historical model, Prompt or Skill details remain unknown.
These fixtures do not prove current provider quality, live execution or release
acceptance. Test doubles and altered copies inside tests keep their existing
scope; the stored inputs are not rewritten to make a regression pass.
