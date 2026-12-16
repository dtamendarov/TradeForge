ALTER TABLE trades RENAME TO old_trades;
ALTER TABLE orders RENAME TO old_orders;
CREATE TABLE orders(
 client_id TEXT NOT NULL, version TEXT NOT NULL REFERENCES versions(id),
 broker_number TEXT, instrument TEXT NOT NULL, side TEXT NOT NULL,
 kind TEXT NOT NULL, price TEXT, lots INTEGER NOT NULL, facts TEXT NOT NULL,
 single_use INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(version,client_id)
);
CREATE UNIQUE INDEX one_primary ON orders(version) WHERE single_use=1;
INSERT INTO orders SELECT *,1 FROM old_orders;
CREATE TABLE trades(
 version TEXT NOT NULL, client_id TEXT NOT NULL, execution_id TEXT NOT NULL,
 data TEXT NOT NULL, PRIMARY KEY(version,client_id,execution_id), FOREIGN KEY(version,client_id) REFERENCES orders(version,client_id)
);
INSERT INTO trades SELECT o.version,t.* FROM old_trades t JOIN old_orders o USING(client_id);
DROP TABLE old_trades;
DROP TABLE old_orders;
CREATE TABLE stops(client_id TEXT NOT NULL,version TEXT NOT NULL REFERENCES versions(id),facts TEXT NOT NULL,PRIMARY KEY(version,client_id));
CREATE TABLE commands(
 broker TEXT NOT NULL,account TEXT NOT NULL,uuid TEXT NOT NULL,
 version TEXT NOT NULL REFERENCES versions(id),action TEXT NOT NULL,
 target TEXT NOT NULL,parameters TEXT NOT NULL,created TEXT NOT NULL,
 state TEXT NOT NULL,checked TEXT NOT NULL,
 PRIMARY KEY(broker,account,uuid)
);
INSERT INTO commands
 SELECT json_extract(m.definition,'$.broker_id'),m.account,o.client_id,o.version,'place',o.client_id,
 json_object('side',o.side,'kind',o.kind,'price',o.price,'lots',o.lots),
 v.saved,json_extract(o.facts,'$.status'),v.saved FROM orders o
 JOIN versions v ON v.id=o.version JOIN mandates m ON m.id=v.mandate;
CREATE TABLE command_changes(
 sequence INTEGER PRIMARY KEY,version TEXT NOT NULL REFERENCES versions(id),
 object_id TEXT NOT NULL,status TEXT NOT NULL,filled INTEGER,reason TEXT,at TEXT NOT NULL
);
PRAGMA user_version=2;
