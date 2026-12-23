"""Tests for RemoteStorage tag editing functionality."""

import os
import socket
from concurrent.futures import ThreadPoolExecutor

import pytest

from qulab.storage.remote import RemoteStorage
from qulab.storage.server import StorageServer

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_REMOTE_TESTS") != "1",
    reason="Remote tests skipped by default. Set RUN_REMOTE_TESTS=1 to run."
)


@pytest.fixture
def remote_storage(local_storage):
    """Exercise the production receive loop against an isolated SQLite store."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    server = StorageServer(local_storage, host="127.0.0.1", port=port)
    with ThreadPoolExecutor(max_workers=1) as worker:
        task = worker.submit(server.run_sync)
        try:
            yield RemoteStorage(server.address, timeout=10.0)
        finally:
            server.stop()
            task.result(timeout=3)


class TestRemoteDocumentTags:
    """Test RemoteStorage document tag editing functionality."""

    def test_create_document_with_tags(self, remote_storage):
        """Test creating a document with tags via remote storage."""
        doc_ref = remote_storage.create_document(
            name="remote_doc",
            data={"key": "value"},
            state="ok",
            tags=["tag1", "tag2"],
        )

        assert doc_ref.id is not None

        # Verify tags via remote get
        doc = remote_storage.get_document(doc_ref.id)
        assert "tag1" in doc.tags
        assert "tag2" in doc.tags

    def test_remote_document_add_tags(self, remote_storage):
        """Test adding tags to a document via RemoteStorage."""
        # Create document with initial tags
        doc_ref = remote_storage.create_document(
            name="remote_doc",
            data={"key": "value"},
            tags=["initial"],
        )

        # Add tags via storage API
        remote_storage.document_add_tags(doc_ref.id, ["tag1", "tag2"])

        # Verify tags
        doc = remote_storage.get_document(doc_ref.id)
        assert "initial" in doc.tags
        assert "tag1" in doc.tags
        assert "tag2" in doc.tags

    def test_remote_document_remove_tags(self, remote_storage):
        """Test removing tags from a document via RemoteStorage."""
        # Create document with tags
        doc_ref = remote_storage.create_document(
            name="remote_doc",
            data={"key": "value"},
            tags=["tag1", "tag2", "tag3"],
        )

        # Remove tags via storage API
        remote_storage.document_remove_tags(doc_ref.id, ["tag2"])

        # Verify tags
        doc = remote_storage.get_document(doc_ref.id)
        assert "tag1" in doc.tags
        assert "tag2" not in doc.tags
        assert "tag3" in doc.tags

    def test_remote_document_set_tags(self, remote_storage):
        """Test setting tags for a document via RemoteStorage."""
        # Create document with initial tags
        doc_ref = remote_storage.create_document(
            name="remote_doc",
            data={"key": "value"},
            tags=["old1", "old2"],
        )

        # Set tags via storage API
        remote_storage.document_set_tags(doc_ref.id, ["new1", "new2"])

        # Verify tags
        doc = remote_storage.get_document(doc_ref.id)
        assert set(doc.tags) == {"new1", "new2"}

    def test_remote_document_add_tag_method(self, remote_storage):
        """Test RemoteDocument.add_tag() method."""
        doc_ref = remote_storage.create_document(
            name="remote_doc",
            data={"key": "value"},
            tags=["initial"],
        )

        doc = remote_storage.get_document(doc_ref.id)
        doc.add_tag("new_tag")

        # Verify tag was added
        assert "new_tag" in doc.tags

        # Reload and verify
        reloaded = remote_storage.get_document(doc_ref.id)
        assert "new_tag" in reloaded.tags

    def test_remote_document_remove_tag_method(self, remote_storage):
        """Test RemoteDocument.remove_tag() method."""
        doc_ref = remote_storage.create_document(
            name="remote_doc",
            data={"key": "value"},
            tags=["tag1", "tag2"],
        )

        doc = remote_storage.get_document(doc_ref.id)
        doc.remove_tag("tag1")

        # Verify tag was removed
        assert "tag1" not in doc.tags
        assert "tag2" in doc.tags

    def test_remote_document_set_tags_method(self, remote_storage):
        """Test RemoteDocument.set_tags() method."""
        doc_ref = remote_storage.create_document(
            name="remote_doc",
            data={"key": "value"},
            tags=["old1", "old2"],
        )

        doc = remote_storage.get_document(doc_ref.id)
        doc.set_tags(["new1", "new2", "new3"])

        # Verify tags
        assert set(doc.tags) == {"new1", "new2", "new3"}

    def test_remote_query_documents_by_tags(self, remote_storage):
        """Test querying documents by tags via RemoteStorage."""
        # Create documents with different tags
        doc1 = remote_storage.create_document(
            name="doc1",
            data={"id": 1},
            tags=["searchable", "tag1"],
        )
        doc2 = remote_storage.create_document(
            name="doc2",
            data={"id": 2},
            tags=["searchable", "tag2"],
        )
        remote_storage.create_document(
            name="doc3",
            data={"id": 3},
            tags=["other"],
        )

        # Query by tag
        results = list(remote_storage.query_documents(tags=["searchable"]))
        assert len(results) == 2
        result_ids = {r.id for r in results}
        assert doc1.id in result_ids
        assert doc2.id in result_ids


class TestRemoteDatasetTags:
    """Test RemoteStorage dataset tag editing functionality."""

    def test_create_dataset_with_tags(self, remote_storage):
        """Test creating a dataset with tags via remote storage."""
        ds_ref = remote_storage.create_dataset(
            name="remote_dataset",
            description={"app": "test"},
            tags=["tag1", "tag2"],
        )

        assert ds_ref.id is not None

        # Verify tags via remote get
        ds = remote_storage.get_dataset(ds_ref.id)
        assert "tag1" in ds.tags
        assert "tag2" in ds.tags

    def test_remote_dataset_add_tags(self, remote_storage):
        """Test adding tags to a dataset via RemoteStorage."""
        # Create dataset with initial tags
        ds_ref = remote_storage.create_dataset(
            name="remote_dataset",
            description={},
            tags=["initial"],
        )

        # Add tags via storage API
        remote_storage.dataset_add_tags(ds_ref.id, ["tag1", "tag2"])

        # Verify tags
        ds = remote_storage.get_dataset(ds_ref.id)
        assert "initial" in ds.tags
        assert "tag1" in ds.tags
        assert "tag2" in ds.tags

    def test_remote_dataset_remove_tags(self, remote_storage):
        """Test removing tags from a dataset via RemoteStorage."""
        # Create dataset with tags
        ds_ref = remote_storage.create_dataset(
            name="remote_dataset",
            description={},
            tags=["tag1", "tag2", "tag3"],
        )

        # Remove tags via storage API
        remote_storage.dataset_remove_tags(ds_ref.id, ["tag2"])

        # Verify tags
        ds = remote_storage.get_dataset(ds_ref.id)
        assert "tag1" in ds.tags
        assert "tag2" not in ds.tags
        assert "tag3" in ds.tags

    def test_remote_dataset_set_tags(self, remote_storage):
        """Test setting tags for a dataset via RemoteStorage."""
        # Create dataset with initial tags
        ds_ref = remote_storage.create_dataset(
            name="remote_dataset",
            description={},
            tags=["old1", "old2"],
        )

        # Set tags via storage API
        remote_storage.dataset_set_tags(ds_ref.id, ["new1", "new2"])

        # Verify tags
        ds = remote_storage.get_dataset(ds_ref.id)
        assert set(ds.tags) == {"new1", "new2"}

    def test_remote_dataset_add_tag_method(self, remote_storage):
        """Test RemoteDataset.add_tag() method."""
        ds_ref = remote_storage.create_dataset(
            name="remote_dataset",
            description={},
            tags=["initial"],
        )

        ds = remote_storage.get_dataset(ds_ref.id)
        ds.add_tag("new_tag")

        # Verify tag was added
        assert "new_tag" in ds.tags

        # Reload and verify
        reloaded = remote_storage.get_dataset(ds_ref.id)
        assert "new_tag" in reloaded.tags

    def test_remote_dataset_remove_tag_method(self, remote_storage):
        """Test RemoteDataset.remove_tag() method."""
        ds_ref = remote_storage.create_dataset(
            name="remote_dataset",
            description={},
            tags=["tag1", "tag2"],
        )

        ds = remote_storage.get_dataset(ds_ref.id)
        ds.remove_tag("tag1")

        # Verify tag was removed
        assert "tag1" not in ds.tags
        assert "tag2" in ds.tags

    def test_remote_dataset_set_tags_method(self, remote_storage):
        """Test RemoteDataset.set_tags() method."""
        ds_ref = remote_storage.create_dataset(
            name="remote_dataset",
            description={},
            tags=["old1", "old2"],
        )

        ds = remote_storage.get_dataset(ds_ref.id)
        ds.set_tags(["new1", "new2", "new3"])

        # Verify tags
        assert set(ds.tags) == {"new1", "new2", "new3"}

    def test_remote_query_datasets_by_tags(self, remote_storage):
        """Test querying datasets by tags via RemoteStorage."""
        # Create datasets with different tags
        ds1 = remote_storage.create_dataset(
            name="ds1",
            description={"id": 1},
            tags=["searchable", "tag1"],
        )
        ds2 = remote_storage.create_dataset(
            name="ds2",
            description={"id": 2},
            tags=["searchable", "tag2"],
        )
        remote_storage.create_dataset(
            name="ds3",
            description={"id": 3},
            tags=["other"],
        )

        # Query by tag
        results = list(remote_storage.query_datasets(tags=["searchable"]))
        assert len(results) == 2
        result_ids = {r.id for r in results}
        assert ds1.id in result_ids
        assert ds2.id in result_ids


def test_remote_dataset_origin(remote_storage):  # pylint: disable=redefined-outer-name
    """Both the lightweight listing and detailed fetch preserve acquisition identifiers."""
    ref = remote_storage.create_dataset("probe", {}, machine="rig2", sample="A")
    remote_storage.create_dataset("probe", {}, machine="rig1", sample="A")
    assert remote_storage.count_datasets(sample="A") == 2
    assert remote_storage.count_datasets(sample="A", machine="rig1") == 1
    match, = remote_storage.query_datasets(machine="rig2", sample="A")
    assert match.id == ref.id and match.machine == "rig2" and match.sample == "A"
    ds = match.get()
    assert ds.machine == "rig2" and ds.sample == "A" and ds.owner_run is None
