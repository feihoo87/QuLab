"""Adapt experiment fields to storage's non-executable numeric streams."""

from qulab.storage import decode_sample, encode_sample

from .backend import Field


def encode(value):
    """Capture the value, validity bits and contribution counts as a typed sample."""
    return encode_sample(value.values, value.valid, value.n_valid)


def decode(sample):
    """Reapply experiment validation after the storage layer has checked the bytes."""
    return Field(*decode_sample(sample))


def publish(db, uid, points):
    """Index the shared block references alongside attempts within the caller's transaction."""
    attempts = {}

    def rows():
        for key, samples in points:
            attempts[key.step_id] = [key.attempt, len(samples)]
            yield key.step_id, samples

    def references():
        for name, step, dtype, array_id, stop in db.write_series(uid, rows()):
            state = attempts[step]
            yield uid, name, step, state[0], dtype, array_id, stop
            state[1] -= 1
            if not state[1]:
                del attempts[step]

    db.executemany("INSERT INTO fields VALUES(?,?,?,?,?,?,?)", references())
