"""友だちの陪審: 要約だけを7日間あずかり、投票を数える。

保存するのは AI が作った要約、票数、期限だけ。投票した人の情報は保存しない。
"""
import datetime as dt
import hashlib
import os
import secrets
import threading

TTL = dt.timedelta(days=7)
CHOICES = ("yes", "maybe", "no")
COLLECTION = "jury_cases"


class StoreUnavailable(Exception):
    pass


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


class MemoryStore:
    """テストとローカル確認用。"""

    def __init__(self):
        self.docs = {}
        self.lock = threading.Lock()

    def put(self, case_id, doc):
        self.docs[case_id] = dict(doc)

    def get(self, case_id):
        doc = self.docs.get(case_id)
        return dict(doc) if doc else None

    def increment(self, case_id, choice):
        with self.lock:
            if case_id in self.docs:
                self.docs[case_id][choice] += 1

    def delete(self, case_id):
        self.docs.pop(case_id, None)

    def purge(self, now):
        for key in [k for k, d in self.docs.items() if d["expires_at"] <= now]:
            del self.docs[key]


class FirestoreStore:
    # 既定の再試行は最長300秒待つ。判定まで巻き込んで止めないよう、再試行せずすぐ諦める
    CALL = {"timeout": 5, "retry": None}

    def __init__(self):
        from google.cloud import firestore
        self.fs = firestore
        self.col = firestore.Client().collection(COLLECTION)

    def put(self, case_id, doc):
        self.col.document(case_id).create(doc, **self.CALL)

    def get(self, case_id):
        snap = self.col.document(case_id).get(**self.CALL)
        return snap.to_dict() if snap.exists else None

    def increment(self, case_id, choice):
        self.col.document(case_id).update({choice: self.fs.Increment(1)}, **self.CALL)

    def delete(self, case_id):
        self.col.document(case_id).delete(**self.CALL)

    def purge(self, now):
        from google.cloud.firestore_v1.base_query import FieldFilter
        query = self.col.where(filter=FieldFilter("expires_at", "<=", now)).limit(50)
        for snap in query.stream(**self.CALL):
            snap.reference.delete(**self.CALL)


class Jury:
    def __init__(self, store=None):
        self._store = store
        self._lock = threading.Lock()
        # サーバーのスレッド（16）を保存先の待ちで使い切らない
        self._slots = threading.BoundedSemaphore(4)

    def _call(self, name, *args):
        if not self._slots.acquire(timeout=2):
            raise StoreUnavailable("Busy")
        try:
            with self._lock:
                if self._store is None:
                    self._store = MemoryStore() if os.getenv("JURY_STORE") == "memory" else FirestoreStore()
            return getattr(self._store, name)(*args)
        except Exception as e:
            raise StoreUnavailable(type(e).__name__) from e
        finally:
            self._slots.release()

    def available(self):
        try:
            self._call("get", "healthcheck")
            return True
        except StoreUnavailable:
            return False

    def create(self, body):
        """(公開ID, 作成者だけが知る削除キー, 期限) を返す。"""
        now = _now()
        self._call("purge", now)
        case_id, owner_key = secrets.token_urlsafe(12), secrets.token_urlsafe(24)
        self._call("put", case_id, {
            "case": body["jury_case"],
            "defense": body["jury_defense"],
            "prosecution": body["jury_prosecution"],
            "score": body["score"],
            "lang": body["lang"],
            "yes": 0, "maybe": 0, "no": 0,
            "owner_hash": _hash(owner_key),
            "expires_at": now + TTL,
        })
        return case_id, owner_key, now + TTL

    def get(self, case_id):
        doc = self._call("get", case_id)
        # 期限が来たものは、削除処理を待たずに見えなくする
        if not doc or doc["expires_at"] <= _now():
            return None
        return doc

    def vote(self, case_id, choice):
        self._call("increment", case_id, choice)

    def delete(self, case_id, owner_key):
        doc = self._call("get", case_id)
        if doc is None:
            return True
        if not secrets.compare_digest(doc["owner_hash"], _hash(owner_key)):
            return False
        self._call("delete", case_id)
        return True
