CREATE TABLE notifications (
  id               CHAR(36) CHARACTER SET ascii PRIMARY KEY,
  client           VARCHAR(64)  NOT NULL,
  event_type       VARCHAR(64)  NOT NULL,
  idempotency_key  VARCHAR(255) CHARACTER SET ascii COLLATE ascii_bin NULL,
  request_hash     BINARY(32)   NOT NULL,
  created_at       DATETIME(3)  NOT NULL DEFAULT (UTC_TIMESTAMP(3)),
  UNIQUE KEY uq_idempotency (client, idempotency_key)
);

-- available_at: cuándo se puede tomar la entrega. En 'pending' es el próximo intento,
-- en 'processing' el fin de la reserva, y es NULL cuando la entrega terminó.
CREATE TABLE deliveries (
  id               CHAR(36) CHARACTER SET ascii PRIMARY KEY,
  notification_id  CHAR(36) CHARACTER SET ascii NOT NULL,
  channel          VARCHAR(32)  NOT NULL,
  status           ENUM('pending', 'processing', 'delivered', 'dead') NOT NULL DEFAULT 'pending',
  message          JSON         NOT NULL,
  attempts         INT UNSIGNED NOT NULL DEFAULT 0,
  available_at     DATETIME(3)  NULL DEFAULT (UTC_TIMESTAMP(3)),
  lease_id         CHAR(36) CHARACTER SET ascii NULL,
  expires_at       DATETIME(3)  NOT NULL,
  dead_reason      VARCHAR(32)  NULL,
  last_error       VARCHAR(500) NULL,
  provider_id      VARCHAR(255) NULL,
  updated_at       DATETIME(3)  NOT NULL DEFAULT (UTC_TIMESTAMP(3)),
  UNIQUE KEY uq_notification_channel (notification_id, channel),
  KEY ix_ready (channel, available_at),
  FOREIGN KEY (notification_id) REFERENCES notifications (id)
);
