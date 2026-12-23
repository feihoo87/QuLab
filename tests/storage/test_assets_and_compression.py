"""Contracts for automatic attachment ownership and physical compression."""

import io
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from qulab.storage import ContentRenderer, LocalStorage, StorageIntegrityError, verify_storage
from qulab.experiment import Archive, Axis, ConfigStore, Experiment, Lab, Simulator, record


def _image():
    buffer = io.BytesIO()
    Image.new("RGB", (800, 400), "navy").save(buffer, "PNG")
    return buffer.getvalue()


def test_attachment_lifecycle(tmp_path):
    """An unbound upload survives until assignment. The final owner releases both files."""
    store = LocalStorage(tmp_path)
    ref = store.create_attachment_from_bytes(_image(), "beam.png", "image/png")
    item = ref.get()
    assert item.ref_count == 0
    with Image.open(io.BytesIO(item.thumbnail())) as thumb:
        assert thumb.format == "PNG" and thumb.size == (256, 128)
    renderer = ContentRenderer(store)
    url = renderer.get_attachment_url(ref.id, format="thumbnail")
    assert url.startswith("data:image/png;base64,")
    assert url in renderer.render_attachment_list([ref.id])
    assert item.read() == _image()
    original = renderer.get_attachment_url(ref.id, format="path")
    ds = store.create_dataset("scan", {}).get()
    ds.add_attachment(ref.id)
    ds.add_attachment(ref.id)
    link = f"![test](attachment://{ref.id})"
    doc = store.create_document("note", {}, content=link, attachments=[ref.id])
    assert item.ref_count == 2
    doc.get().remove_attachment(ref.id)
    assert item.ref_count == 2 and not ref.delete()
    ds.delete()
    assert item.ref_count == 1
    assert not verify_storage(tmp_path, full=True)["errors"]
    assert doc.delete()
    assert store.count_attachments() == 0
    assert not list(store.chunks_path.rglob(item.thumbnail_hash))
    assert not Path(original).exists()
    other = store.create_attachment_from_bytes(b"not an image", "bad.png", "image/png")
    assert other.id != ref.id and other.get().thumbnail() is None
    assert not ref.delete()


def test_mention_replacement_and_shared_content(tmp_path):
    """Replacing a content link must not unlink bytes referenced as document text."""
    store = LocalStorage(tmp_path)
    doc = store.create_document("shared", {}, content="same bytes")
    ref = store.create_attachment_from_bytes(b"same bytes", "note.txt", "text/plain")
    ds = store.create_dataset("owner", {}, content=f"attachment://{ref.id}").get()
    assert ref.get().ref_count == 1
    ds.save_content(f"retained attachment://{ref.id}")
    assert ref.get().ref_count == 1
    ds.save_content("gone")
    with pytest.raises(KeyError):
        ref.get()
    assert doc.get().content == "same bytes"


@pytest.mark.parametrize("codec", ["lz4", "zstd"])
def test_numeric_compression(tmp_path, codec):
    """Read a mixed stream and fixed-array cuts after reopening without codec settings."""
    store = LocalStorage(tmp_path, compression=codec)
    ds = store.create_dataset("packed", {}).get()
    source = np.arange(64, dtype=">i4")
    ds.append_many(((i,), {"v": source}) for i in range(400))
    fixed = np.tile(source.reshape((8, 8)), (12000, 1))
    ds.set_array("fixed", fixed)
    reopened = LocalStorage(tmp_path)
    value = reopened.get_dataset(ds.id).get_array("v")
    assert value.file.stat().st_size < 400 * source.nbytes // 2
    assert value.at((256,)).tobytes() == source.tobytes()
    assert value.toarray().tobytes() == source.tobytes() * 400
    large = reopened.get_dataset(ds.id).get_array("fixed")
    np.testing.assert_array_equal(large[32000:34000], fixed[32000:34000])
    np.testing.assert_array_equal(large[-1], fixed[-1])
    assert not verify_storage(tmp_path, full=True)["errors"]
    with large.file.open("r+b") as stream:
        stream.seek(-1, 2)
        last = stream.read(1)[0]
        stream.seek(-1, 2)
        stream.write(bytes([last ^ 1]))
    np.testing.assert_array_equal(large[:2], fixed[:2])
    with pytest.raises(StorageIntegrityError):
        large.toarray()
    assert verify_storage(tmp_path, full=True)["errors"]


@pytest.mark.parametrize("codec", ["lz4", "zstd"])
def test_compressed_run(tmp_path, codec):
    """A live run and its imported multi-point blocks must decode identically."""

    def acquire(step):
        return {"q": np.full(2048, step.point.step_id, dtype="c8")}

    archive = Archive(LocalStorage(tmp_path / "a", compression=codec))
    lab = Lab(ConfigStore({}), Simulator({"measure": acquire}, version="test"), archive)
    run = lab.run(
        Experiment(
            name="test",
            program="measure",
            axes=(Axis("x", range(8)),),
            shots=2048,
            outputs={"iq": record("q")},
        )
    )
    assert run.execution_status == "completed" and run.archive_status == "sealed"
    restored = Archive(LocalStorage(tmp_path / "b", compression=codec)).import_run(
        run.export(tmp_path / "out")
    )
    assert restored.data.at(3).fields["iq"].values[90] == 3
    np.testing.assert_array_equal(restored.data["iq"].values, run.data["iq"].values)
    assert restored.dataset.get_array("iq").file.stat().st_size < 4096


def test_shared_thumbnail_and_recovery(tmp_path):
    """An interrupted cleanup resumes on open, without deleting a surviving preview."""
    store = LocalStorage(tmp_path)
    preview = store.create_attachment_from_bytes(_image(), "a.png", "image/png").get()
    # A different PNG encoding of the same pixels produces the same thumbnail.
    buffer = io.BytesIO()
    Image.new("RGB", (800, 400), "navy").save(buffer, "PNG", compress_level=1)
    shared = store.create_attachment_from_bytes(buffer.getvalue(), "b.png", "image/png").get()
    assert preview.id != shared.id and preview.thumbnail_hash == shared.thumbnail_hash
    owner = store.create_document("one", {}, attachments=[preview.id])
    second = owner.get().save(store)
    assert preview.ref_count == 2
    assert owner.delete() and preview.ref_count == 1
    original = Path(ContentRenderer(store).get_attachment_url(preview.id, format="path"))
    with store.engine.begin() as conn:
        conn.exec_driver_sql(
            "DELETE FROM document_attachments WHERE document_id=?", (second.id,)
        )
    assert original.exists() and preview.ref_count == 0
    reopened = LocalStorage(tmp_path)
    assert not original.exists() and reopened.get_attachment(shared.id).thumbnail()
    assert shared.delete()
    assert not list(store.chunks_path.rglob(shared.thumbnail_hash))
