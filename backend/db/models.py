import uuid
from datetime import datetime
from sqlalchemy import (
    Column, String, Integer, Float, Boolean, Text, DateTime,
    ForeignKey, Numeric, Index, Date, CheckConstraint
)
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import DeclarativeBase, relationship
from sqlalchemy.sql import func
from pgvector.sqlalchemy import Vector


class Base(DeclarativeBase):
    pass


def new_uuid():
    return str(uuid.uuid4())


class Tester(Base):
    """A person invited to try the online demo (scripts/testers.py manages them)."""
    __tablename__ = "testers"

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    username = Column(String, unique=True, nullable=False)  # stored lower-case
    password_hash = Column(String, nullable=False)          # backend/auth/passwords.py
    is_active = Column(Boolean, nullable=False, default=True)
    is_admin = Column(Boolean, nullable=False, default=False)
    session_version = Column(Integer, nullable=False, default=1)  # bumped on reset/disable: logs out old sessions
    note = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_login_at = Column(DateTime(timezone=True), nullable=True)


class TesterEvent(Base):
    """Who did what: logins, failed logins, customers and conversations
    created, limits hit. Ids are plain strings (no FKs) so purging demo
    customers never touches this history."""
    __tablename__ = "tester_events"

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    tester_id = Column(UUID(as_uuid=False), nullable=True)  # null: failed login for an unknown username
    kind = Column(String, nullable=False)
    detail = Column(JSONB, nullable=False, default=dict)
    ip_hash = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_tester_events_tester", "tester_id", "created_at"),
    )


class DailySpend(Base):
    """Measured agent cost per UTC day, for the site-wide daily budget."""
    __tablename__ = "daily_spend"

    day = Column(Date, primary_key=True)
    cost_usd = Column(Numeric(12, 6), nullable=False, default=0)
    turns = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Customer(Base):
    __tablename__ = "customers"

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    name = Column(String, nullable=False)
    email = Column(String, unique=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    metadata_ = Column("metadata", JSONB, default=dict)
    tester_id = Column(UUID(as_uuid=False), ForeignKey("testers.id"), nullable=True, index=True)  # demo customer's owner

    orders = relationship("Order", back_populates="customer")
    conversations = relationship("Conversation", back_populates="customer")
    refunds = relationship("Refund", back_populates="customer")


class Product(Base):
    __tablename__ = "products"

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    name = Column(String, nullable=False)
    category = Column(String, nullable=False)  # electronics, clothing, home_goods, accessories
    price = Column(Numeric(10, 2), nullable=False)
    return_window_days = Column(Integer, nullable=False, default=30)
    warranty_months = Column(Integer, nullable=True)
    final_sale = Column(Boolean, nullable=False, default=False)
    metadata_ = Column("metadata", JSONB, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    order_items = relationship("OrderItem", back_populates="product")


ORDER_STATUSES = (
    "placed", "processing", "shipped", "delivered",
    "return_in_progress", "returned", "cancelled", "refunded",
)


class Order(Base):
    __tablename__ = "orders"
    # Same constraint the migrations create (003, widened in 008), so the
    # model-built test schema rejects an unknown status just like production.
    __table_args__ = (
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in ORDER_STATUSES) + ")",
            name="orders_status_check",
        ),
        Index("idx_orders_customer", "customer_id"),
    )

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    customer_id = Column(UUID(as_uuid=False), ForeignKey("customers.id"), nullable=False)
    status = Column(String, nullable=False)  # one of ORDER_STATUSES
    total_amount = Column(Numeric(10, 2), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    delivered_at = Column(DateTime(timezone=True), nullable=True)

    customer = relationship("Customer", back_populates="orders")
    items = relationship("OrderItem", back_populates="order")
    refunds = relationship("Refund", back_populates="order")


class OrderItem(Base):
    __tablename__ = "order_items"

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    order_id = Column(UUID(as_uuid=False), ForeignKey("orders.id"), nullable=False)
    product_id = Column(UUID(as_uuid=False), ForeignKey("products.id"), nullable=False)
    quantity = Column(Integer, nullable=False, default=1)
    price_at_purchase = Column(Numeric(10, 2), nullable=False)

    order = relationship("Order", back_populates="items")
    product = relationship("Product", back_populates="order_items")


class Refund(Base):
    __tablename__ = "refunds"

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    order_id = Column(UUID(as_uuid=False), ForeignKey("orders.id"), nullable=False)
    customer_id = Column(UUID(as_uuid=False), ForeignKey("customers.id"), nullable=False)
    amount = Column(Numeric(10, 2), nullable=False)
    reason = Column(String, nullable=False)  # defective, changed_mind, wrong_item, late_delivery, other
    status = Column(String, nullable=False, default="requested")  # requested, approved, rejected, processed
    initiated_by = Column(String, nullable=False, default="customer")  # customer, agent, system
    conversation_id = Column(UUID(as_uuid=False), ForeignKey("conversations.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    processed_at = Column(DateTime(timezone=True), nullable=True)

    order = relationship("Order", back_populates="refunds")
    customer = relationship("Customer", back_populates="refunds")

    __table_args__ = (
        Index("idx_refunds_customer", "customer_id"),
    )


class Conversation(Base):
    __tablename__ = "conversations"

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    customer_id = Column(UUID(as_uuid=False), ForeignKey("customers.id"), nullable=False)
    status = Column(String, nullable=False, default="active")  # active, resolved, escalated
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    ended_at = Column(DateTime(timezone=True), nullable=True)
    summary = Column(Text, nullable=True)
    turn_state = Column(JSONB, nullable=True)
    messages_purged = Column(Boolean, default=False)
    csat_score = Column(Integer, nullable=True)  # 1-5
    csat_comment = Column(Text, nullable=True)
    csat_tags = Column(JSONB, nullable=True)  # list of CSAT_TAGS values (backend/routers/webhooks.py)
    tester_id = Column(UUID(as_uuid=False), ForeignKey("testers.id"), nullable=True, index=True)

    customer = relationship("Customer", back_populates="conversations")
    messages = relationship("Message", back_populates="conversation")
    audit_logs = relationship("AuditLog", back_populates="conversation")
    escalations = relationship("Escalation", back_populates="conversation")
    turns = relationship("Turn", back_populates="conversation")

    __table_args__ = (
        Index("idx_conversations_customer", "customer_id"),
        Index("idx_conversations_status", "status"),
        Index(
            "idx_conversations_csat",
            "csat_score",
            postgresql_where="csat_score IS NOT NULL",
        ),
    )


class Message(Base):
    __tablename__ = "messages"

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    conversation_id = Column(UUID(as_uuid=False), ForeignKey("conversations.id"), nullable=False)
    role = Column(String, nullable=False)  # customer, agent, system
    content = Column(Text, nullable=False)
    agent_type = Column(String, nullable=True)  # supervisor, knowledge, action, escalation
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    conversation = relationship("Conversation", back_populates="messages")
    audit_logs = relationship("AuditLog", back_populates="message")

    __table_args__ = (
        Index("idx_messages_conversation", "conversation_id"),
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    conversation_id = Column(UUID(as_uuid=False), ForeignKey("conversations.id"), nullable=False)
    message_id = Column(UUID(as_uuid=False), ForeignKey("messages.id"), nullable=True)
    agent_type = Column(String, nullable=False)
    action = Column(String, nullable=False)
    input_data = Column(JSONB, default=dict)
    output_data = Column(JSONB, default=dict)
    routing_decision = Column(String, nullable=True)
    confidence = Column(Float, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    conversation = relationship("Conversation", back_populates="audit_logs")
    message = relationship("Message", back_populates="audit_logs")

    __table_args__ = (
        Index("idx_audit_conversation", "conversation_id"),
        Index("idx_audit_message", "message_id"),
    )


class Escalation(Base):
    __tablename__ = "escalations"

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    conversation_id = Column(UUID(as_uuid=False), ForeignKey("conversations.id"), nullable=False)
    reason = Column(String, nullable=False)  # one of ESCALATION_TRIGGER_REASONS in backend/agents/escalation.py (single source of truth)
    agent_confidence = Column(Float, nullable=True)
    context_summary = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    conversation = relationship("Conversation", back_populates="escalations")

    __table_args__ = (
        Index("idx_escalations_conversation", "conversation_id"),
        Index("idx_escalations_reason", "reason"),
    )


class KBDocument(Base):
    __tablename__ = "kb_documents"

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    filename = Column(String, nullable=False)
    title = Column(String, nullable=False)
    category = Column(String, nullable=False)  # returns, shipping, payments, products, account, warranty
    version = Column(Integer, default=1)
    ingested_at = Column(DateTime(timezone=True), server_default=func.now())
    metadata_ = Column("metadata", JSONB, default=dict)

    chunks = relationship("KBChunk", back_populates="document", cascade="all, delete-orphan")


class KBChunk(Base):
    __tablename__ = "kb_chunks"

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    document_id = Column(UUID(as_uuid=False), ForeignKey("kb_documents.id"), nullable=False)
    chunk_text = Column(Text, nullable=False)
    chunk_index = Column(Integer, nullable=False)
    embedding = Column(Vector(1536), nullable=True)
    chunk_tsv = Column(TSVECTOR, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    document = relationship("KBDocument", back_populates="chunks")

    __table_args__ = (
        Index("idx_kb_chunks_document", "document_id"),
    )


class Turn(Base):
    """One agent turn's telemetry — the pipeline steps the demo's "behind the
    scenes" panel renders, persisted so the timeline can be replayed, and so the
    admin dashboard and evals can read the same structure the live stream sends."""
    __tablename__ = "turns"

    id = Column(UUID(as_uuid=False), primary_key=True, default=new_uuid)
    conversation_id = Column(UUID(as_uuid=False), ForeignKey("conversations.id"), nullable=False)
    index = Column(Integer, nullable=False)  # 1-based turn number within the conversation
    customer_message_id = Column(UUID(as_uuid=False), ForeignKey("messages.id"), nullable=True)
    agent_message_id = Column(UUID(as_uuid=False), ForeignKey("messages.id"), nullable=True)
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    latency_ms = Column(Integer, nullable=True)
    llm_calls = Column(Integer, nullable=True)
    prompt_tokens = Column(Integer, nullable=True)
    completion_tokens = Column(Integer, nullable=True)
    cost_usd = Column(Numeric(10, 6), nullable=True)
    cost_basis = Column(String, nullable=False, default="unavailable")  # measured | unavailable
    events = Column(JSONB, nullable=False, default=list)  # ordered pipeline steps (backend/demo/events.py)
    escalation_reason = Column(String, nullable=True)
    context_summary = Column(Text, nullable=True)
    error = Column(String, nullable=True)  # graph_timeout | graph_error | None

    conversation = relationship("Conversation", back_populates="turns")

    __table_args__ = (
        Index("idx_turns_conversation", "conversation_id"),
    )
