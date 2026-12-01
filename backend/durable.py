"""Collection handles for data that must survive a crash or a change of the MongoDB primary.

Match results, coin balances, coin history and settlement progress are written with a journaled majority
write concern and read from the primary with majority read concern, whatever the connection string says.
A write that times out has an UNKNOWN result: it may still have been stored. Callers must read it back or
repeat it in a way that is safe to repeat, and never assume that it failed.
"""

from motor.motor_asyncio import AsyncIOMotorCollection
from pymongo import ReadPreference, WriteConcern
from pymongo.read_concern import ReadConcern

WRITE_TIMEOUT_MS = 10_000


def durable(collection):
    """The same collection with safe settings (anything else, such as a test double, is returned unchanged)."""
    if not isinstance(collection, AsyncIOMotorCollection):
        return collection
    return collection.with_options(
        read_preference=ReadPreference.PRIMARY,
        read_concern=ReadConcern("majority"),
        write_concern=WriteConcern("majority", wtimeout=WRITE_TIMEOUT_MS, j=True),
    )
