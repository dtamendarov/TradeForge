CREATE TABLE installation(id TEXT PRIMARY KEY, check_mac BLOB NOT NULL);
CREATE TABLE profiles(
 id TEXT PRIMARY KEY, format INTEGER NOT NULL,
 fingerprint BLOB NOT NULL CHECK(length(fingerprint)=32),
 adapter TEXT NOT NULL, environment TEXT NOT NULL,
 created TEXT NOT NULL, last_login TEXT NOT NULL,
 UNIQUE(format,fingerprint)
);
CREATE TABLE mandates(
 id TEXT PRIMARY KEY, profile TEXT NOT NULL REFERENCES profiles(id),
 account TEXT NOT NULL, instrument TEXT NOT NULL, revision INTEGER NOT NULL,
 definition TEXT NOT NULL
);
CREATE INDEX account_history ON mandates(profile,account);
CREATE TABLE versions(
 id TEXT PRIMARY KEY, mandate TEXT NOT NULL REFERENCES mandates(id),
 number INTEGER NOT NULL, revision INTEGER NOT NULL, status TEXT NOT NULL,
 data TEXT NOT NULL, snapshot TEXT NOT NULL, saved TEXT NOT NULL,
 UNIQUE(mandate,number)
);
CREATE TABLE orders(
 client_id TEXT PRIMARY KEY, version TEXT UNIQUE NOT NULL REFERENCES versions(id),
 broker_number TEXT, instrument TEXT NOT NULL, side TEXT NOT NULL,
 kind TEXT NOT NULL, price TEXT NOT NULL, lots INTEGER NOT NULL, facts TEXT NOT NULL
);
CREATE TABLE trades(
 client_id TEXT REFERENCES orders(client_id), execution_id TEXT NOT NULL,
 data TEXT NOT NULL, PRIMARY KEY(client_id,execution_id)
);
CREATE TABLE events(
 sequence INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL,
 mandate TEXT NOT NULL REFERENCES mandates(id), version TEXT NOT NULL REFERENCES versions(id),
 data TEXT NOT NULL
);
CREATE TABLE reservations(
 broker TEXT NOT NULL, account TEXT NOT NULL, instrument TEXT NOT NULL,
 version TEXT UNIQUE NOT NULL REFERENCES versions(id), reason TEXT NOT NULL,
 PRIMARY KEY(broker,account,instrument)
);
PRAGMA user_version=1;
