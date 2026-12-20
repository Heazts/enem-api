from __future__ import annotations

import hashlib

from importer.source_validation import verify_local_source_documents, verify_source_file


def test_source_file_verification_streams_hash_and_size(tmp_path):
    source = tmp_path / "source.pdf"
    content = b"official test pdf bytes"
    source.write_bytes(content)
    expected_hash = hashlib.sha256(content).hexdigest()

    assert (
        verify_source_file(
            source,
            expected_sha256=expected_hash,
            expected_size=len(content),
        )
        == []
    )
    assert verify_source_file(
        source,
        expected_sha256="0" * 64,
        expected_size=len(content) + 1,
    ) == ["sha256_mismatch", "byte_size_mismatch"]


def test_local_source_validation_rejects_paths_outside_raw_directory(seeded, clean_db, tmp_path):
    document = seeded["document"]
    document.local_path = "../outside.pdf"
    clean_db.commit()

    report = verify_local_source_documents(clean_db, project_root=tmp_path)

    assert report["ok"] is False
    assert report["findings"][0]["problems"] == ["local_path_outside_data_raw"]
