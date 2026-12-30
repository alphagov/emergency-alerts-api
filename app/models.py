import datetime
import uuid
from typing import Optional

from dateutil.relativedelta import relativedelta
from emergency_alerts_utils.admin_action import (
    ADMIN_ACTION_LIST,
    ADMIN_STATUS_LIST,
)
from emergency_alerts_utils.template import BroadcastMessageTemplate
from emergency_alerts_utils.xml.cap import (
    convert_utc_datetime_to_cap_standard_string,
)
from flask import current_app, url_for
from geoalchemy2 import Geometry
from sqlalchemy import CheckConstraint, Index, UniqueConstraint
from sqlalchemy.dialects.postgresql import INET, JSON, JSONB, UUID
from sqlalchemy.ext.associationproxy import association_proxy
from sqlalchemy.ext.declarative import declared_attr
from sqlalchemy.schema import Sequence

from app import db, encryption
from app.hashing import check_hash, hashpw
from app.history_meta import Versioned
from app.utils import (
    DATETIME_FORMAT,
    DATETIME_FORMAT_NO_TIMEZONE,
    get_dt_string_or_none,
    get_interval_seconds_or_none,
    get_uuid_string_or_none,
)

BROADCAST_TYPE = "broadcast"
TEMPLATE_TYPES = [BROADCAST_TYPE]

template_types = db.Enum(*TEMPLATE_TYPES, name="template_type")

SMS_AUTH_TYPE = "sms_auth"
EMAIL_AUTH_TYPE = "email_auth"
WEBAUTHN_AUTH_TYPE = "webauthn_auth"
USER_AUTH_TYPES = [SMS_AUTH_TYPE, EMAIL_AUTH_TYPE, WEBAUTHN_AUTH_TYPE]

DELIVERY_STATUS_CALLBACK_TYPE = "delivery_status"
SERVICE_CALLBACK_TYPES = [DELIVERY_STATUS_CALLBACK_TYPE]


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def filter_null_value_fields(obj):
    return dict(filter(lambda x: x[1] is not None, obj.items()))


class HistoryModel:
    @classmethod
    def from_original(cls, original):
        history = cls()
        history.update_from_original(original)
        return history

    def update_from_original(self, original):
        for c in self.__table__.columns:
            # in some cases, columns may have different names to their underlying db column -  so only copy those
            # that we can, and leave it up to subclasses to deal with any oddities/properties etc.
            if hasattr(original, c.name):
                setattr(self, c.name, getattr(original, c.name))
            else:
                current_app.logger.debug("{} has no column {} to copy from".format(original, c.name))


class User(db.Model):
    __tablename__ = "users"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = db.Column(db.String, nullable=False, index=True, unique=False)
    email_address = db.Column(db.String(255), nullable=False, index=True, unique=True)
    email_address_changed_at = db.Column(db.DateTime, index=False, unique=False, nullable=True)
    created_at = db.Column(db.DateTime, index=False, unique=False, nullable=False, default=datetime.datetime.utcnow)
    updated_at = db.Column(db.DateTime, index=False, unique=False, nullable=True, onupdate=datetime.datetime.utcnow)
    _password = db.Column(db.String, index=False, unique=False, nullable=False)
    mobile_number = db.Column(db.String, index=False, unique=False, nullable=True)
    password_changed_at = db.Column(
        db.DateTime, index=False, unique=False, nullable=False, default=datetime.datetime.utcnow
    )
    logged_in_at = db.Column(db.DateTime, nullable=True)
    failed_login_count = db.Column(db.Integer, nullable=False, default=0)
    state = db.Column(db.String, nullable=False, default="pending")
    platform_admin_capable = db.Column(db.Boolean, nullable=False, default=False)
    # To become a platform admin on next login if not in the past: (will be NULL-ed on redemption)
    platform_admin_redemption = db.Column(db.DateTime, nullable=True, default=None)
    current_session_id = db.Column(UUID(as_uuid=True), nullable=True)
    auth_type = db.Column(db.String, db.ForeignKey("auth_type.name"), index=True, nullable=False, default=SMS_AUTH_TYPE)
    email_access_validated_at = db.Column(
        db.DateTime, index=False, unique=False, nullable=False, default=datetime.datetime.utcnow
    )

    # either email auth or a mobile number must be provided
    CheckConstraint("auth_type in ('email_auth', 'webauthn_auth') or mobile_number is not null")

    services = db.relationship("Service", secondary="user_to_service", backref="users")
    organisations = db.relationship("Organisation", secondary="user_to_organisation", backref="users")

    @property
    def password(self):
        raise AttributeError("Password not readable")

    @property
    def can_use_webauthn(self):
        if self.platform_admin_capable:
            return True

        if self.auth_type == "webauthn_auth":
            return True

        return any(
            str(service.organisation_id) == current_app.config["BROADCAST_ORGANISATION_ID"]
            or str(service.id) == current_app.config["NOTIFY_SERVICE_ID"]
            for service in self.services
        )

    @password.setter
    def password(self, password):
        self._password = hashpw(password)

    def check_password(self, password):
        return check_hash(password, self._password)

    def get_permissions(self, service_id=None):
        from app.dao.permissions_dao import permission_dao

        if service_id:
            return [x.permission for x in permission_dao.get_permissions_by_user_id_and_service_id(self.id, service_id)]

        retval = {}
        for x in permission_dao.get_permissions_by_user_id(self.id):
            service_id = str(x.service_id)
            if service_id not in retval:
                retval[service_id] = []
            retval[service_id].append(x.permission)
        return retval

    def serialize(self):
        return {
            "id": self.id,
            "name": self.name,
            "email_address": self.email_address,
            "email_address_changed_at": get_dt_string_or_none(self.email_address_changed_at),
            "auth_type": self.auth_type,
            "current_session_id": self.current_session_id,
            "failed_login_count": self.failed_login_count,
            "email_access_validated_at": self.email_access_validated_at.strftime(DATETIME_FORMAT),
            "logged_in_at": get_dt_string_or_none(self.logged_in_at),
            "mobile_number": self.mobile_number,
            "organisations": [x.id for x in self.organisations if x.active],
            "password_changed_at": self.password_changed_at.strftime(DATETIME_FORMAT_NO_TIMEZONE),
            "permissions": self.get_permissions(),
            # TODO: Remove this one after admin is fully deployed and uses _capable and _redemption:
            "platform_admin": self.platform_admin_capable,
            "platform_admin_capable": self.platform_admin_capable,
            "platform_admin_redemption": get_dt_string_or_none(self.platform_admin_redemption),
            "services": [x.id for x in self.services if x.active],
            "can_use_webauthn": self.can_use_webauthn,
            "state": self.state,
        }

    def serialize_for_users_list(self):
        return {
            "id": self.id,
            "name": self.name,
            "email_address": self.email_address,
            "mobile_number": self.mobile_number,
        }


class ServiceUser(db.Model):
    __tablename__ = "user_to_service"
    user_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), primary_key=True)
    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"), primary_key=True)

    __table_args__ = (UniqueConstraint("user_id", "service_id", name="uix_user_to_service"),)


user_to_organisation = db.Table(
    "user_to_organisation",
    db.Model.metadata,
    db.Column("user_id", UUID(as_uuid=True), db.ForeignKey("users.id")),
    db.Column("organisation_id", UUID(as_uuid=True), db.ForeignKey("organisation.id")),
    UniqueConstraint("user_id", "organisation_id", name="uix_user_to_organisation"),
)


user_folder_permissions = db.Table(
    "user_folder_permissions",
    db.Model.metadata,
    db.Column("user_id", UUID(as_uuid=True), primary_key=True),
    db.Column("template_folder_id", UUID(as_uuid=True), db.ForeignKey("template_folder.id"), primary_key=True),
    db.Column("service_id", UUID(as_uuid=True), primary_key=True),
    db.ForeignKeyConstraint(["user_id", "service_id"], ["user_to_service.user_id", "user_to_service.service_id"]),
    db.ForeignKeyConstraint(["template_folder_id", "service_id"], ["template_folder.id", "template_folder.service_id"]),
)


EMAIL_AUTH = "email_auth"
EDIT_FOLDER_PERMISSIONS = "edit_folder_permissions"

SERVICE_PERMISSION_TYPES = [
    BROADCAST_TYPE,
    EMAIL_AUTH,
    EDIT_FOLDER_PERMISSIONS,
]


class ServicePermissionTypes(db.Model):
    __tablename__ = "service_permission_types"

    name = db.Column(db.String(255), primary_key=True)


class Domain(db.Model):
    __tablename__ = "domain"
    domain = db.Column(db.String(255), primary_key=True)
    organisation_id = db.Column("organisation_id", UUID(as_uuid=True), db.ForeignKey("organisation.id"), nullable=False)


ORGANISATION_TYPES = [
    "central",
    "local",
    "nhs_central",
    "nhs_local",
    "nhs_gp",
    "emergency_service",
    "school_or_college",
    "other",
]

CROWN_ORGANISATION_TYPES = ["nhs_central"]
NON_CROWN_ORGANISATION_TYPES = ["local", "nhs_local", "nhs_gp", "emergency_service", "school_or_college"]


class OrganisationTypes(db.Model):
    __tablename__ = "organisation_types"

    name = db.Column(db.String(255), primary_key=True)
    is_crown = db.Column(db.Boolean, nullable=True)


class Organisation(db.Model):
    __tablename__ = "organisation"
    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, unique=False)
    name = db.Column(db.String(255), nullable=False, unique=True, index=True)
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=True, onupdate=datetime.datetime.utcnow)
    crown = db.Column(db.Boolean, nullable=True)
    organisation_type = db.Column(
        db.String(255),
        db.ForeignKey("organisation_types.name"),
        unique=False,
        nullable=True,
    )

    domains = db.relationship(
        "Domain",
    )

    notes = db.Column(db.Text, nullable=True)

    @property
    def live_services(self):
        return [service for service in self.services if service.active and not service.restricted]

    @property
    def domain_list(self):
        return [domain.domain for domain in self.domains]

    def serialize(self):
        return {
            "id": str(self.id),
            "name": self.name,
            "active": self.active,
            "crown": self.crown,
            "organisation_type": self.organisation_type,
            "domains": self.domain_list,
            "count_of_live_services": len(self.live_services),
            "notes": self.notes,
        }

    def serialize_for_list(self):
        return {
            "name": self.name,
            "id": str(self.id),
            "active": self.active,
            "count_of_live_services": len(self.live_services),
            "domains": self.domain_list,
            "organisation_type": self.organisation_type,
        }


class ServiceEmail(db.Model):
    """
    This table is used to store contact email addresses for services.
    """

    __tablename__ = "service_email"

    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"), primary_key=True)
    email_address = db.Column(db.String(255), primary_key=True)
    service = db.relationship("Service", back_populates="alert_notification_addresses")

    def serialize(self):
        return {
            "service_id": self.service_id,
            "email_address": self.email_address,
        }


class Service(db.Model, Versioned):
    __tablename__ = "services"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = db.Column(db.String(255), nullable=False, unique=True)
    created_at = db.Column(db.DateTime, index=False, unique=False, nullable=False, default=datetime.datetime.utcnow)
    updated_at = db.Column(db.DateTime, index=False, unique=False, nullable=True, onupdate=datetime.datetime.utcnow)
    active = db.Column(db.Boolean, index=False, unique=False, nullable=False, default=True)
    restricted = db.Column(db.Boolean, index=False, unique=False, nullable=False)
    created_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), index=True, nullable=False)
    created_by = db.relationship("User", foreign_keys=[created_by_id])
    organisation_type = db.Column(
        db.String(255),
        db.ForeignKey("organisation_types.name"),
        unique=False,
        nullable=True,
    )
    crown = db.Column(db.Boolean, index=False, nullable=True)
    go_live_user_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), nullable=True)
    go_live_user = db.relationship("User", foreign_keys=[go_live_user_id])
    go_live_at = db.Column(db.DateTime, nullable=True)

    organisation_id = db.Column(UUID(as_uuid=True), db.ForeignKey("organisation.id"), index=True, nullable=True)
    organisation = db.relationship("Organisation", backref="services")

    notes = db.Column(db.Text, nullable=True)

    allowed_broadcast_provider = association_proxy("service_broadcast_providers", "provider")
    broadcast_channel = association_proxy("service_broadcast_settings", "channel")

    alert_notification_addresses = db.relationship(
        "ServiceEmail", back_populates="service", cascade="all, delete-orphan", order_by="ServiceEmail.email_address"
    )

    @classmethod
    def from_json(cls, data):
        """
        Assumption: data has been validated appropriately.

        Returns a Service object based on the provided data. Deserialises created_by to created_by_id as marshmallow
        would.
        """
        # validate json with marshmallow
        fields = data.copy()

        fields["created_by_id"] = fields.pop("created_by")

        return cls(**fields)

    def has_permission(self, permission):
        return permission in [p.permission for p in self.permissions]

    def serialize_for_org_dashboard(self):
        return {
            "id": str(self.id),
            "name": self.name,
            "active": self.active,
            "restricted": self.restricted,
        }

    def get_available_broadcast_providers(self):
        # There may be future checks here if we add, for example, platform admin level provider killswitches.
        providers = set(self.allowed_broadcast_provider) & current_app.config["ENABLED_CBCS"]
        return list(providers)


class ServicePermission(db.Model):
    __tablename__ = "service_permissions"

    service_id = db.Column(
        UUID(as_uuid=True), db.ForeignKey("services.id"), primary_key=True, index=True, nullable=False
    )
    permission = db.Column(
        db.String(255), db.ForeignKey("service_permission_types.name"), index=True, primary_key=True, nullable=False
    )
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow, nullable=False)

    service_permission_types = db.relationship(Service, backref=db.backref("permissions", cascade="all, delete-orphan"))

    def __repr__(self):
        return "<{} has service permission: {}>".format(self.service_id, self.permission)


MOBILE_TYPE = "mobile"
EMAIL_TYPE = "email"
SMS_TYPE = "sms"


class ServiceInboundApi(db.Model, Versioned):
    __tablename__ = "service_inbound_api"
    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"), index=True, nullable=False, unique=True)
    service = db.relationship("Service", backref="inbound_api")
    url = db.Column(db.String(), nullable=False)
    _bearer_token = db.Column("bearer_token", db.String(), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.relationship("User")
    updated_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), index=True, nullable=False)

    @property
    def bearer_token(self):
        if self._bearer_token:
            return encryption.decrypt(self._bearer_token)
        return None

    @bearer_token.setter
    def bearer_token(self, bearer_token):
        if bearer_token:
            self._bearer_token = encryption.encrypt(str(bearer_token))

    def serialize(self):
        return {
            "id": str(self.id),
            "service_id": str(self.service_id),
            "url": self.url,
            "updated_by_id": str(self.updated_by_id),
            "created_at": self.created_at.strftime(DATETIME_FORMAT),
            "updated_at": get_dt_string_or_none(self.updated_at),
        }


class ServiceCallbackApi(db.Model, Versioned):
    __tablename__ = "service_callback_api"
    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"), index=True, nullable=False)
    service = db.relationship("Service", backref="service_callback_api")
    url = db.Column(db.String(), nullable=False)
    callback_type = db.Column(db.String(), db.ForeignKey("service_callback_type.name"), nullable=True)
    _bearer_token = db.Column("bearer_token", db.String(), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.relationship("User")
    updated_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), index=True, nullable=False)

    __table_args__ = (UniqueConstraint("service_id", "callback_type", name="uix_service_callback_type"),)

    @property
    def bearer_token(self):
        if self._bearer_token:
            return encryption.decrypt(self._bearer_token)
        return None

    @bearer_token.setter
    def bearer_token(self, bearer_token):
        if bearer_token:
            self._bearer_token = encryption.encrypt(str(bearer_token))

    def serialize(self):
        return {
            "id": str(self.id),
            "service_id": str(self.service_id),
            "url": self.url,
            "updated_by_id": str(self.updated_by_id),
            "created_at": self.created_at.strftime(DATETIME_FORMAT),
            "updated_at": get_dt_string_or_none(self.updated_at),
        }


class ServiceCallbackType(db.Model):
    __tablename__ = "service_callback_type"

    name = db.Column(db.String, primary_key=True)


# API keys should be rotated by this age. We revoke them manually, so the policy is enforced
# by a scheduled Slack warning (see check_api_key_expiry) rather than by rejecting the key.
API_KEY_MAX_AGE_MONTHS = 12
API_KEY_EXPIRY_WARNING_DAYS = 28


class ApiKey(db.Model, Versioned):
    __tablename__ = "api_keys"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = db.Column(db.String(255), nullable=False)
    _secret = db.Column("secret", db.String(255), unique=True, nullable=False)
    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"), index=True, nullable=False)
    service = db.relationship("Service", backref="api_keys")
    key_type = db.Column(db.String(255), db.ForeignKey("key_types.name"), index=True, nullable=False)
    expiry_date = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, index=False, unique=False, nullable=False, default=datetime.datetime.utcnow)
    updated_at = db.Column(db.DateTime, index=False, unique=False, nullable=True, onupdate=datetime.datetime.utcnow)
    created_by = db.relationship("User")
    created_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), index=True, nullable=False)
    expiry_warning_sent_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        Index("uix_service_to_key_name", "service_id", "name", unique=True, postgresql_where=expiry_date.is_(None)),
    )

    @property
    def scheduled_expiry_date(self):
        """
        The date this key reaches its maximum age and is due to be revoked.

        Not to be confused with `expiry_date`, which is when the key was actually revoked.
        """
        if self.created_at is None:
            return None
        return (self.created_at + relativedelta(months=API_KEY_MAX_AGE_MONTHS)).date()

    @property
    def secret(self):
        if self._secret:
            return encryption.decrypt(self._secret)
        return None

    @secret.setter
    def secret(self, secret):
        if secret:
            self._secret = encryption.encrypt(str(secret))


class KeyTypes(db.Model):
    __tablename__ = "key_types"

    name = db.Column(db.String(255), primary_key=True)


class TemplateFolder(db.Model):
    __tablename__ = "template_folder"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"), nullable=False)
    name = db.Column(db.String, nullable=False)
    parent_id = db.Column(UUID(as_uuid=True), db.ForeignKey("template_folder.id"), nullable=True)

    service = db.relationship("Service", backref="all_template_folders")
    parent = db.relationship("TemplateFolder", remote_side=[id], backref="subfolders")
    users = db.relationship(
        "ServiceUser",
        uselist=True,
        backref=db.backref("folders", foreign_keys="user_folder_permissions.c.template_folder_id"),
        secondary="user_folder_permissions",
        primaryjoin="TemplateFolder.id == user_folder_permissions.c.template_folder_id",
    )

    __table_args__ = (UniqueConstraint("id", "service_id", name="ix_id_service_id"), {})

    def serialize(self):
        return {
            "id": self.id,
            "name": self.name,
            "parent_id": self.parent_id,
            "service_id": self.service_id,
            "users_with_permission": self.get_users_with_permission(),
        }

    def is_parent_of(self, other):
        while other.parent is not None:
            if other.parent == self:
                return True
            other = other.parent
        return False

    def get_users_with_permission(self):
        service_users = self.users
        users_with_permission = [str(service_user.user_id) for service_user in service_users]

        return users_with_permission


template_folder_map = db.Table(
    "template_folder_map",
    db.Model.metadata,
    # template_id is a primary key as a template can only belong in one folder
    db.Column("template_id", UUID(as_uuid=True), db.ForeignKey("templates.id"), primary_key=True, nullable=False),
    db.Column("template_folder_id", UUID(as_uuid=True), db.ForeignKey("template_folder.id"), nullable=False),
)


PRECOMPILED_TEMPLATE_NAME = "Pre-compiled PDF"


class TemplateBase(db.Model):
    __abstract__ = True

    def __init__(self, **kwargs):
        if "template_type" in kwargs:
            self.template_type = kwargs.pop("template_type")

        super().__init__(**kwargs)

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reference = db.Column(db.String(255), nullable=False)
    template_type = db.Column(template_types, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)
    updated_at = db.Column(db.DateTime, onupdate=datetime.datetime.utcnow)
    content = db.Column(db.Text, nullable=False)
    archived = db.Column(db.Boolean, nullable=False, default=False)
    broadcast_data = db.Column(JSONB(none_as_null=True), nullable=True)
    areas = db.Column(JSONB(none_as_null=True), nullable=False, default=dict)

    @declared_attr
    def service_id(cls):
        return db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"), index=True, nullable=False)

    @declared_attr
    def created_by_id(cls):
        return db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), index=True, nullable=False)

    @declared_attr
    def created_by(cls):
        return db.relationship("User")

    def _as_utils_template(self):
        if self.template_type == BROADCAST_TYPE:
            return BroadcastMessageTemplate(self.__dict__)

    def serialize_for_v2(self):
        serialized = {
            "id": str(self.id),
            "type": self.template_type,
            "created_at": self.created_at.strftime(DATETIME_FORMAT),
            "updated_at": get_dt_string_or_none(self.updated_at),
            "created_by": self.created_by.email_address,
            "version": self.version,
            "body": self.content,
            "reference": self.reference,
            "areas": self.areas,
        }

        return serialized


class Template(TemplateBase):
    __tablename__ = "templates"

    service = db.relationship("Service", backref="templates")
    version = db.Column(db.Integer, default=0, nullable=False)

    folder = db.relationship(
        "TemplateFolder",
        secondary=template_folder_map,
        uselist=False,
        # eagerly load the folder whenever the template object is fetched
        lazy="joined",
        backref=db.backref("templates"),
    )

    def get_link(self):
        # TODO: use "/v2/" route once available
        return url_for(
            "template.get_template_by_id_and_service_id",
            service_id=self.service_id,
            template_id=self.id,
            _external=True,
        )

    @classmethod
    def from_json(cls, data, folder):
        """
        Assumption: data has been validated appropriately.
        Returns a Template object based on the provided data.
        """
        fields = data.copy()

        fields["created_by_id"] = fields.pop("created_by")
        fields["service_id"] = fields.pop("service")
        fields["folder"] = folder
        return cls(**fields)


class TemplateHistory(TemplateBase):
    __tablename__ = "templates_history"

    service = db.relationship("Service")
    version = db.Column(db.Integer, primary_key=True, nullable=False)

    def get_link(self):
        return url_for("v2_template.get_template_by_id", template_id=self.id, version=self.version, _external=True)


VERIFY_CODE_TYPES = [EMAIL_TYPE, SMS_TYPE]


class VerifyCode(db.Model):
    __tablename__ = "verify_codes"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), index=True, nullable=False)
    user = db.relationship("User", backref=db.backref("verify_codes", lazy="dynamic"))
    _code = db.Column(db.String, nullable=False)
    code_type = db.Column(
        db.Enum(*VERIFY_CODE_TYPES, name="verify_code_types"), index=False, unique=False, nullable=False
    )
    expiry_datetime = db.Column(db.DateTime, nullable=False)
    code_used = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, index=False, unique=False, nullable=False, default=utc_now)

    @property
    def code(self):
        return self._code

    @code.setter
    def code(self, cde):
        self._code = cde

    def check_code(self, cde):
        return cde == self._code


INVITE_PENDING = "pending"
INVITE_ACCEPTED = "accepted"
INVITE_CANCELLED = "cancelled"
INVITED_USER_STATUS_TYPES = [INVITE_PENDING, INVITE_ACCEPTED, INVITE_CANCELLED]


class InviteStatusType(db.Model):
    __tablename__ = "invite_status_type"

    name = db.Column(db.String, primary_key=True)


class InvitedUser(db.Model):
    __tablename__ = "invited_users"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email_address = db.Column(db.String(255), nullable=False)
    user_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), index=True, nullable=False)
    from_user = db.relationship("User")
    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"), index=True, unique=False)
    service = db.relationship("Service")
    created_at = db.Column(db.DateTime, index=False, unique=False, nullable=False, default=datetime.datetime.utcnow)
    status = db.Column(
        db.Enum(*INVITED_USER_STATUS_TYPES, name="invited_users_status_types"), nullable=False, default=INVITE_PENDING
    )
    permissions = db.Column(db.String, nullable=False)
    auth_type = db.Column(db.String, db.ForeignKey("auth_type.name"), index=True, nullable=False, default=SMS_AUTH_TYPE)
    folder_permissions = db.Column(JSONB(none_as_null=True), nullable=False, default=[])

    # would like to have used properties for this but haven't found a way to make them
    # play nice with marshmallow yet
    def get_permissions(self):
        return self.permissions.split(",")

    def serialize(self):
        return {
            "id": str(self.id),
            "email_address": self.email_address,
            "user_id": str(self.user_id),
            "service_id": str(self.service_id),
            "created_at": self.created_at.strftime(DATETIME_FORMAT),
            "status": self.status,
            "auth_type": self.auth_type,
        }


class InvitedOrganisationUser(db.Model):
    __tablename__ = "invited_organisation_users"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email_address = db.Column(db.String(255), nullable=False)
    invited_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), nullable=False)
    invited_by = db.relationship("User")
    organisation_id = db.Column(UUID(as_uuid=True), db.ForeignKey("organisation.id"), nullable=False)
    organisation = db.relationship("Organisation")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)

    status = db.Column(db.String, db.ForeignKey("invite_status_type.name"), nullable=False, default=INVITE_PENDING)

    def serialize(self):
        return {
            "id": str(self.id),
            "email_address": self.email_address,
            "invited_by": str(self.invited_by_id),
            "organisation": str(self.organisation_id),
            "created_at": self.created_at.strftime(DATETIME_FORMAT),
            "status": self.status,
        }


# Service Permissions
MANAGE_USERS = "manage_users"
MANAGE_TEMPLATES = "manage_templates"
MANAGE_API_KEYS = "manage_api_keys"
PLATFORM_ADMIN = "platform_admin"
VIEW_ACTIVITY = "view_activity"
CREATE_BROADCASTS = "create_broadcasts"
APPROVE_BROADCASTS = "approve_broadcasts"
CANCEL_BROADCASTS = "cancel_broadcasts"
REJECT_BROADCASTS = "reject_broadcasts"

# List of permissions
PERMISSION_LIST = [
    MANAGE_USERS,
    MANAGE_TEMPLATES,
    MANAGE_API_KEYS,
    PLATFORM_ADMIN,
    VIEW_ACTIVITY,
    CREATE_BROADCASTS,
    APPROVE_BROADCASTS,
    CANCEL_BROADCASTS,
    REJECT_BROADCASTS,
]


class Permission(db.Model):
    __tablename__ = "permissions"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Service id is optional, if the service is omitted we will assume the permission is not service specific.
    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"), index=True, unique=False, nullable=True)
    service = db.relationship("Service")
    user_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), index=True, nullable=False)
    user = db.relationship("User")
    permission = db.Column(
        db.Enum(*PERMISSION_LIST, name="permission_types"), index=False, unique=False, nullable=False
    )
    created_at = db.Column(db.DateTime, index=False, unique=False, nullable=False, default=datetime.datetime.utcnow)

    __table_args__ = (UniqueConstraint("service_id", "user_id", "permission", name="uix_service_user_permission"),)


class AdminAction(db.Model):
    __tablename__ = "admin_actions"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"), index=True, nullable=True)
    service = db.relationship("Service")
    action_type = db.Column(db.Enum(*ADMIN_ACTION_LIST, name="admin_action_types"), nullable=False)
    action_data = db.Column(JSON, nullable=False)  # Params for the relevant action

    created_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), index=True, nullable=False)
    created_by = db.relationship("User", foreign_keys=[created_by_id])
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    status = db.Column(db.Enum(*ADMIN_STATUS_LIST, name="admin_action_status_types"), nullable=False)

    reviewed_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), index=True, nullable=True)
    reviewed_by = db.relationship("User", foreign_keys=[reviewed_by_id])
    reviewed_at = db.Column(db.DateTime, nullable=True)

    def serialize(self):
        return {
            "id": str(self.id),
            "service_id": str(self.service_id) if self.service_id else None,
            "action_type": self.action_type,
            "action_data": self.action_data,
            "created_by": str(self.created_by_id),
            "created_at": str(self.created_at.strftime(DATETIME_FORMAT)),
            "status": self.status,
            "reviewed_by": str(self.reviewed_by_id) if self.reviewed_by_id else None,
            "reviewed_at": str(self.reviewed_at.strftime(DATETIME_FORMAT)) if self.reviewed_at else None,
        }


class Event(db.Model):
    __tablename__ = "events"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_type = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, index=False, unique=False, nullable=False, default=datetime.datetime.utcnow)
    data = db.Column(JSON, nullable=False)


class AuthType(db.Model):
    __tablename__ = "auth_type"

    name = db.Column(db.String, primary_key=True)


class BroadcastStatusType(db.Model):
    __tablename__ = "broadcast_status_type"
    DRAFT = "draft"
    PENDING_APPROVAL = "pending-approval"
    REJECTED = "rejected"
    BROADCASTING = "broadcasting"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    TECHNICAL_FAILURE = "technical-failure"
    RETURNED = "returned"

    STATUSES = [DRAFT, PENDING_APPROVAL, REJECTED, BROADCASTING, COMPLETED, CANCELLED, TECHNICAL_FAILURE, RETURNED]

    # a broadcast message can be edited while in one of these states
    PRE_BROADCAST_STATUSES = [DRAFT, PENDING_APPROVAL, REJECTED, RETURNED]
    LIVE_STATUSES = [BROADCASTING, COMPLETED, CANCELLED]

    # these are only the transitions we expect to administer via the API code.
    ALLOWED_STATUS_TRANSITIONS = {
        DRAFT: {REJECTED, PENDING_APPROVAL},
        PENDING_APPROVAL: {REJECTED, BROADCASTING, RETURNED},
        REJECTED: {},
        BROADCASTING: {COMPLETED, CANCELLED},
        COMPLETED: {},
        CANCELLED: {},
        TECHNICAL_FAILURE: {},
        RETURNED: {PENDING_APPROVAL},
    }

    name = db.Column(db.String, primary_key=True)


class BroadcastMessage(db.Model):
    """
    This is for creating a message, viewing it in notify, adding areas, approvals, drafts, etc. Notify logic before
    hitting send.
    """

    __tablename__ = "broadcast_message"
    __table_args__ = (
        db.ForeignKeyConstraint(
            ["template_id", "template_version"],
            ["templates_history.id", "templates_history.version"],
        ),
        {},
    )

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"))
    service = db.relationship("Service", backref="broadcast_messages")

    template_id = db.Column(UUID(as_uuid=True), nullable=True)
    template_version = db.Column(db.Integer, nullable=True)
    template = db.relationship("TemplateHistory", backref="broadcast_messages")

    _personalisation = db.Column(db.String, nullable=True)
    content = db.Column(db.String, nullable=False)
    rejection_reason = db.Column(db.String, nullable=True)
    # defaults to empty dict
    areas = db.Column(JSONB(none_as_null=True), nullable=False, default=dict)

    status = db.Column(
        db.String, db.ForeignKey("broadcast_status_type.name"), nullable=False, default=BroadcastStatusType.DRAFT
    )

    duration = db.Column(db.Interval, nullable=True)  # isn't updated if user cancels

    # these times are related to the actual broadcast, rather than auditing purposes
    starts_at = db.Column(db.DateTime, nullable=True)
    finishes_at = db.Column(db.DateTime, nullable=True)  # also isn't updated if user cancels

    # Set to true after GovUK has (re)published after being requested to
    finished_govuk_acknowledged: bool = db.Column(db.Boolean, nullable=False, default=False)

    # Set to true to stop the message being shown on the current/past alert
    # page of the Admin UI or rendered on the gov.uk/alerts page/feed
    exclude: bool = db.Column(db.Boolean, nullable=False, default=False)

    # these times correspond to when
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)
    approved_at = db.Column(db.DateTime, nullable=True)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    rejected_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True, onupdate=datetime.datetime.utcnow)
    submitted_at = db.Column(db.DateTime, nullable=True)

    created_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), nullable=True)
    approved_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), nullable=True)
    cancelled_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), nullable=True)
    rejected_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), nullable=True)
    submitted_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), nullable=True)
    updated_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id])
    approved_by = db.relationship("User", foreign_keys=[approved_by_id])
    cancelled_by = db.relationship("User", foreign_keys=[cancelled_by_id])
    rejected_by = db.relationship("User", foreign_keys=[rejected_by_id])
    submitted_by = db.relationship("User", foreign_keys=[submitted_by_id])
    updated_by = db.relationship("User", foreign_keys=[updated_by_id])

    created_by_api_key_id = db.Column(UUID(as_uuid=True), db.ForeignKey("api_keys.id"), nullable=True)
    cancelled_by_api_key_id = db.Column(UUID(as_uuid=True), db.ForeignKey("api_keys.id"), nullable=True)
    created_by_api_key = db.relationship("ApiKey", foreign_keys=[created_by_api_key_id])
    cancelled_by_api_key = db.relationship("ApiKey", foreign_keys=[cancelled_by_api_key_id])
    rejected_by_api_key_id = db.Column(UUID(as_uuid=True), db.ForeignKey("api_keys.id"), nullable=True)
    rejected_by_api_key = db.relationship("ApiKey", foreign_keys=[rejected_by_api_key_id])

    extra_content = db.Column(db.String, nullable=True)

    reference = db.Column(db.String(255), nullable=True)
    cap_event = db.Column(db.String(255), nullable=True)

    stubbed = db.Column(db.Boolean, nullable=False)

    CheckConstraint("created_by_id is not null or created_by_api_key_id is not null")

    @property
    def personalisation(self):
        if self._personalisation:
            return encryption.decrypt(self._personalisation)
        return {}

    @personalisation.setter
    def personalisation(self, personalisation):
        self._personalisation = encryption.encrypt(personalisation or {})

    def serialize(self):
        return {
            "id": str(self.id),
            "reference": self.reference,
            "cap_event": self.cap_event,
            "service_id": str(self.service_id),
            "template_id": str(self.template_id) if self.template else None,
            "template_version": self.template_version,
            "template_name": self.template.reference if (self.template and self.template.reference) else None,
            "personalisation": self.personalisation if self.template else None,
            "content": self.content,
            "extra_content": self.extra_content or None,
            "areas": self.areas,
            "status": self.status,
            "duration": get_interval_seconds_or_none(self.duration),
            "starts_at": get_dt_string_or_none(self.starts_at),
            "finishes_at": get_dt_string_or_none(self.finishes_at),
            "created_at": get_dt_string_or_none(self.created_at),
            "approved_at": get_dt_string_or_none(self.approved_at),
            "cancelled_at": get_dt_string_or_none(self.cancelled_at),
            "rejected_at": get_dt_string_or_none(self.rejected_at),
            "updated_at": get_dt_string_or_none(self.updated_at),
            "submitted_at": get_dt_string_or_none(self.submitted_at),
            "created_by_id": get_uuid_string_or_none(self.created_by_id),
            "submitted_by_id": get_uuid_string_or_none(self.submitted_by_id),
            "updated_by_id": get_uuid_string_or_none(self.updated_by_id),
            "approved_by_id": get_uuid_string_or_none(self.approved_by_id),
            "cancelled_by_id": get_uuid_string_or_none(self.cancelled_by_id),
            "rejected_by_id": get_uuid_string_or_none(self.rejected_by_id),
            "rejection_reason": self.rejection_reason if self.rejection_reason else None,
            "rejected_by_api_key_id": self.rejected_by_api_key_id or None,
            "finished_govuk_acknowledged": self.finished_govuk_acknowledged,
        }


class BroadcastMessageHistory(db.Model):
    __tablename__ = "broadcast_message_history"
    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    broadcast_message_id = db.Column(UUID(as_uuid=True), db.ForeignKey("broadcast_message.id"))
    reference = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    content = db.Column(db.String, nullable=False)
    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"))
    created_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), nullable=True)
    areas = db.Column(JSONB(none_as_null=True), nullable=False, default=dict)
    duration = db.Column(db.Interval, nullable=True)
    extra_content = db.Column(db.String, nullable=True)

    def serialize(self):
        return {
            "id": str(self.id),
            "broadcast_message_id": str(self.broadcast_message_id),
            "reference": self.reference,
            "service_id": str(self.service_id),
            "content": self.content,
            "areas": self.areas,
            "created_at": get_dt_string_or_none(self.created_at),
            "created_by_id": get_uuid_string_or_none(self.created_by_id),
            "duration": get_interval_seconds_or_none(self.duration),
            "extra_content": self.extra_content,
        }


class BroadcastMessageEditReasons(db.Model):
    __tablename__ = "broadcast_message_edit_reasons"
    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    broadcast_message_id = db.Column(UUID(as_uuid=True), db.ForeignKey("broadcast_message.id"))
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    submitted_at = db.Column(db.DateTime, nullable=False)
    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"))
    created_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), nullable=True)
    submitted_by_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), nullable=True)
    edit_reason = db.Column(db.String, nullable=False)

    def serialize(self):
        return {
            "id": str(self.id),
            "broadcast_message_id": str(self.broadcast_message_id),
            "service_id": str(self.service_id),
            "created_at": get_dt_string_or_none(self.created_at),
            "submitted_at": get_dt_string_or_none(self.submitted_at),
            "created_by_id": get_uuid_string_or_none(self.created_by_id),
            "edit_reason": str(self.edit_reason),
            "submitted_by_id": get_uuid_string_or_none(self.submitted_by_id),
        }


class BroadcastEventMessageType:
    ALERT = "alert"
    UPDATE = "update"
    CANCEL = "cancel"

    MESSAGE_TYPES = [ALERT, UPDATE, CANCEL]


class BroadcastEvent(db.Model):
    """
    This table represents an instruction that we will send to the broadcast providers. It directly correlates with an
    instruction from the admin - to broadcast a message, to cancel an existing message, or to update an existing one.

    We should be able to create the complete CAP message without joining from this to any other tables, eg
    template, service, or broadcast_message.

    The only exception to this is that we will have to join to itself to find other broadcast_events with the
    same broadcast_message_id when building up the `<references>` xml field for updating/cancelling an existing message.

    As such, this shouldn't have foreign keys to things that can change or be deleted.
    """

    __tablename__ = "broadcast_event"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"))
    service = db.relationship("Service")

    broadcast_message_id = db.Column(UUID(as_uuid=True), db.ForeignKey("broadcast_message.id"), nullable=False)
    broadcast_message = db.relationship("BroadcastMessage", backref="events")

    # this is used for <sent> in the cap xml
    sent_at = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)

    # msgType. alert, cancel, or update. (other options in the spec are "ack" and "error")
    message_type = db.Column(db.String, nullable=False)

    # this will be json containing anything that isnt hardcoded in utils/cbc proxy. for now just body but may grow to
    # include, eg, title, headline, instructions.
    transmitted_content = db.Column(JSONB(none_as_null=True), nullable=True)
    # unsubstantiated reckon: even if we're sending a cancel, we'll still need to provide areas
    transmitted_areas = db.Column(JSONB(none_as_null=True), nullable=False, default=list)
    transmitted_sender = db.Column(db.String(), nullable=False)

    # we may only need this starts_at if this is scheduled for the future. Interested to see how this affects
    # updates/cancels (ie: can you schedule an update for the future?)
    transmitted_starts_at = db.Column(db.DateTime, nullable=True)
    transmitted_finishes_at = db.Column(db.DateTime, nullable=True)

    @property
    def reference(self):
        notify_email_domain = current_app.config["NOTIFY_EMAIL_DOMAIN"]
        return f"https://www.{notify_email_domain}/," f"{self.id}," f"{self.sent_at_as_cap_datetime_string}"

    @property
    def sent_at_as_cap_datetime_string(self):
        return self.formatted_datetime_for("sent_at")

    @property
    def transmitted_finishes_at_as_cap_datetime_string(self):
        return self.formatted_datetime_for("transmitted_finishes_at")

    def formatted_datetime_for(self, property_name):
        return convert_utc_datetime_to_cap_standard_string(getattr(self, property_name))

    def get_provider_message(self, provider) -> Optional["BroadcastProviderMessage"]:
        return next(
            (provider_message for provider_message in self.provider_messages if provider_message.provider == provider),
            None,
        )

    def serialize(self):
        return {
            "id": str(self.id),
            "service_id": str(self.service_id),
            "broadcast_message_id": str(self.broadcast_message_id),
            # sent_at is required by BroadcastMessageTemplate.from_broadcast_event
            "sent_at": self.sent_at.strftime(DATETIME_FORMAT),
            "message_type": self.message_type,
            "transmitted_content": self.transmitted_content,
            "transmitted_areas": self.transmitted_areas,
            "transmitted_sender": self.transmitted_sender,
            "transmitted_starts_at": get_dt_string_or_none(self.transmitted_starts_at),
            # transmitted_finishes_at is required by BroadcastMessageTemplate.from_broadcast_event
            "transmitted_finishes_at": self.transmitted_finishes_at.strftime(DATETIME_FORMAT),
        }


class BroadcastProvider:
    EE = "ee"
    VODAFONE = "vodafone"
    THREE = "three"
    O2 = "o2"

    PROVIDERS = [EE, O2, THREE, VODAFONE]


ALL_BROADCAST_PROVIDERS = BroadcastProvider.PROVIDERS

# These should be stable as they're used for display by admin:
BROADCAST_PROVIDER_STATUS_TECHNICAL_FAILURE = "technical-failure"  # (Unused)
BROADCAST_PROVIDER_STATUS_SENDING = "sending"  # Task started to send to CBC
BROADCAST_PROVIDER_STATUS_ACK = "returned-ack"  # Received ack response from CBC
BROADCAST_PROVIDER_STATUS_ERR = "returned-error"  # Received error response from CBC (retrying logic should reattempt)
BROADCAST_PROVIDER_STATUS_ERR_RETRY_EXHAUSTED = (
    "returned-error-retry-exhausted"  # The task has been picked up from the DLQ - it won't be retried automatically
)

FAILED_BROADCAST_PROVIDER_STATUSES = [
    BROADCAST_PROVIDER_STATUS_TECHNICAL_FAILURE,
    BROADCAST_PROVIDER_STATUS_ERR,
    BROADCAST_PROVIDER_STATUS_ERR_RETRY_EXHAUSTED,
]

ALL_BROADCAST_PROVIDER_STATUSES = [
    BROADCAST_PROVIDER_STATUS_TECHNICAL_FAILURE,
    BROADCAST_PROVIDER_STATUS_SENDING,
    BROADCAST_PROVIDER_STATUS_ACK,
    BROADCAST_PROVIDER_STATUS_ERR,
    BROADCAST_PROVIDER_STATUS_ERR_RETRY_EXHAUSTED,
]


class BroadcastProviderMessageStatus(db.Model):
    """
    Represents a status update to a parent BroadcastProviderMessage, from which timings between
    events and retry attempts can be interpreted between rows.
    """

    __tablename__ = "broadcast_provider_message_status"

    # We use a sequence instead of UUID as we need something to order, and datetime
    # may not have the accuracy (and in unit tests with frozen time is awkward)
    sequence = Sequence("broadcast_provider_message_status_seq")

    id = db.Column(db.Integer, sequence, server_default=sequence.next_value(), primary_key=True)

    broadcast_provider_message_id = db.Column(UUID(as_uuid=True), db.ForeignKey("broadcast_provider_message.id"))
    broadcast_provider_message = db.relationship("BroadcastProviderMessage", back_populates="statuses")

    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    status = db.Column(
        db.Enum(*ALL_BROADCAST_PROVIDER_STATUSES, name="broadcast_provider_message_status_types"), nullable=False
    )
    # Only set for errors:
    error_detail = db.Column(JSONB(none_as_null=True), nullable=True)


class BroadcastProviderMessage(db.Model):
    """
    A row in this table represents the XML blob sent to a single provider.
    """

    __tablename__ = "broadcast_provider_message"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    broadcast_event_id = db.Column(UUID(as_uuid=True), db.ForeignKey("broadcast_event.id"))
    broadcast_event = db.relationship("BroadcastEvent", backref="provider_messages")

    # 'ee', 'three', 'vodafone', etc
    provider = db.Column(db.String)

    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    statuses = db.relationship(
        "BroadcastProviderMessageStatus",
        back_populates="broadcast_provider_message",
        # Newest ones at the end
        order_by="asc(BroadcastProviderMessageStatus.id)",
    )

    UniqueConstraint(broadcast_event_id, provider)

    message_number = association_proxy("broadcast_provider_message_number", "broadcast_provider_message_number")

    def get_latest_status_entry(self) -> BroadcastProviderMessageStatus | None:
        return self.statuses[-1] if len(self.statuses) > 0 else None


class BroadcastProviderMessageNumber(db.Model):
    """
    To send IBAG messages via the CBC proxy to Nokia CBC appliances, Notify must generate and store a numeric
    message_number alongside the message ID (GUID).
    Subsequent messages (Update, Cancel) in IBAG format must reference the original message_number & message_id.
    This model relates broadcast_provider_message_id to that numeric message_number.
    """

    __tablename__ = "broadcast_provider_message_number"

    sequence = Sequence("broadcast_provider_message_number_seq")
    broadcast_provider_message_number = db.Column(
        db.Integer, sequence, server_default=sequence.next_value(), primary_key=True
    )
    broadcast_provider_message_id = db.Column(
        UUID(as_uuid=True), db.ForeignKey("broadcast_provider_message.id"), nullable=False
    )
    broadcast_provider_message = db.relationship(
        "BroadcastProviderMessage", backref=db.backref("broadcast_provider_message_number", uselist=False)
    )


class ServiceBroadcastSettings(db.Model):
    """
    Every broadcast service should have one and only one row in this table.
    """

    __tablename__ = "service_broadcast_settings"

    PUBLIC_CHANNEL = ["severe", "government"]

    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"), primary_key=True, nullable=False)
    service = db.relationship(Service, backref=db.backref("service_broadcast_settings", uselist=False))
    channel = db.Column(db.String(255), db.ForeignKey("broadcast_channel_types.name"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=True, onupdate=datetime.datetime.utcnow)


class ServiceBroadcastProviders(db.Model):
    """
    Every broadcast service has one row per MNO to which it sends broadcasts.
    """

    __tablename__ = "service_broadcast_providers"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    service_id = db.Column(UUID(as_uuid=True), db.ForeignKey("services.id"), nullable=False)
    service = db.relationship(Service, backref=db.backref("service_broadcast_providers", uselist=True))
    provider = db.Column(db.String, db.ForeignKey("broadcast_provider_types.name"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)


class BroadcastChannelTypes(db.Model):
    __tablename__ = "broadcast_channel_types"

    name = db.Column(db.String(255), primary_key=True)


class BroadcastProviderTypes(db.Model):
    __tablename__ = "broadcast_provider_types"

    name = db.Column(db.String(255), primary_key=True)


class WebauthnCredential(db.Model):
    """
    A table that stores data for registered webauthn credentials.
    """

    __tablename__ = "webauthn_credential"

    id = db.Column(UUID(as_uuid=True), primary_key=True, nullable=False, default=uuid.uuid4)

    user_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.id"), nullable=False)
    user = db.relationship(User, backref=db.backref("webauthn_credentials"))

    name = db.Column(db.String, nullable=False)

    # base64 encoded CBOR. used for logging in. https://w3c.github.io/webauthn/#sctn-attested-credential-data
    credential_data = db.Column(db.String, nullable=False)

    # base64 encoded CBOR. used for auditing. https://www.w3.org/TR/webauthn-2/#authenticatorattestationresponse
    registration_response = db.Column(db.String, nullable=False)

    created_at = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=True, onupdate=datetime.datetime.utcnow)

    logged_in_at = db.Column(db.DateTime, nullable=True)

    def serialize(self):
        return {
            "id": str(self.id),
            "user_id": str(self.user_id),
            "name": self.name,
            "credential_data": self.credential_data,
            "created_at": self.created_at.strftime(DATETIME_FORMAT),
            "updated_at": get_dt_string_or_none(self.updated_at),
            "logged_in_at": get_dt_string_or_none(self.logged_in_at),
        }


class FeatureToggle(db.Model):
    """
    This table is used to store feature toggles that can be updated with the intention
    of changing the application's behaviour in some way, without having to run an
    entire deployment just for that change.
    """

    __tablename__ = "feature_toggles"

    name = db.Column(db.String(255), primary_key=True)
    is_enabled = db.Column(db.Boolean, nullable=False)
    display_html = db.Column(db.String, nullable=True)

    def serialize(self):
        return {"name": self.name, "is_enabled": self.is_enabled, "display_html": self.display_html}


class FailedLogin(db.Model):
    """
    This table is used to store failed logins.
    """

    __tablename__ = "failed_logins"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    ip = db.Column(INET)
    attempted_at = db.Column(db.DateTime, index=True, unique=False, nullable=False, default=utc_now)

    def serialize(self):
        return {
            "id": self.id,
            "ip": self.ip,
            "attempted_at": self.attempted_at,
        }


class PasswordHistory(db.Model):
    """
    This table is used to store historic passwords.
    """

    __tablename__ = "password_history"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = db.Column(UUID(as_uuid=True), default=uuid.uuid4)
    _password = db.Column(db.String, index=False, unique=False, nullable=False)
    password_changed_at = db.Column(db.DateTime, index=True, unique=False, nullable=False, default=utc_now)

    @property
    def password(self):
        raise AttributeError("Password not readable")

    @password.setter
    def password(self, password):
        self._password = hashpw(password)

    def check_password(self, password):
        return check_hash(password, self._password)

    def serialize(self):
        return {
            "id": self.id,
            "user_id": self.user_id,
            "_password": self._password,
            "password_changed_at": self.password_changed_at,
        }


class CommonPasswords(db.Model):
    """
    This table is used to store common passwords.
    """

    __tablename__ = "common_passwords"

    password = db.Column(db.String, primary_key=True, index=True, unique=True, nullable=False)

    def serialize(self):
        return {
            "password": self.password,
        }


class Populations(db.Model):
    """
    This table is used to store the population data.
    """

    __tablename__ = "populations"
    id = db.Column(db.String, primary_key=True)
    geometry = db.Column(Geometry("GEOMETRY", srid=4326), nullable=False)
    density = db.Column(db.Float, nullable=False)

    def serialize(self):
        return {"id": self.id, "geometry": self.geometry, "density": self.density}


PUBLISH_PROGRESS_PENDING = "pending"
PUBLISH_PROGRESS_IN_PROGRESS = "in_progress"
PUBLISH_PROGRESS_FINISHED = "finished"
PUBLISH_PROGRESS_CANCELLED = "cancelled"  # E.g. if a partial progress is canceled in favour of a 'full' one

PUBLISH_PROGRESS_STATUSES = [
    PUBLISH_PROGRESS_PENDING,
    PUBLISH_PROGRESS_IN_PROGRESS,
    PUBLISH_PROGRESS_FINISHED,
    PUBLISH_PROGRESS_CANCELLED,
]


class PublishTaskProgress(db.Model):
    """
    This table is used to keep track of the progress of gov.uk/alerts Publish tasks.
    """

    __tablename__ = "publish_task_progress"
    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id = db.Column(db.String, index=True, unique=False, nullable=True)
    status = db.Column(
        db.Enum(*PUBLISH_PROGRESS_STATUSES, name="publish_task_progress_status_types"),
        default=PUBLISH_PROGRESS_IN_PROGRESS,
        nullable=False,
    )
    trace_id = db.Column(db.String, nullable=True)
    last_published_file = db.Column(db.String, nullable=True)
    started_at = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)
    last_activity_at = db.Column(
        db.DateTime, nullable=True, onupdate=datetime.datetime.utcnow, default=datetime.datetime.utcnow
    )
    finished_at = db.Column(db.DateTime, nullable=True)

    def serialize(self):
        return {
            "id": self.id,
            "task_id": self.task_id,
            "status": self.status,
            "last_published_file": self.last_published_file,
            "started_at": self.started_at,
            "last_activity_at": self.last_activity_at,
            "finished_at": self.finished_at,
        }


class RouteAdvisor(db.Model):
    """
    This table is used to store latest known live routes between our infrastructure and CBCs.
    """

    __tablename__ = "route_advisor"

    mno = db.Column(db.String(255), primary_key=True)
    proxy = db.Column(db.String, nullable=False)
    target = db.Column(db.String, nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now())

    def serialize(self):
        return {
            "mno": self.mno,
            "proxy": self.proxy,
            "target": self.target,
            "updated_at": self.updated_at,
        }


class GeographyType(db.Model):
    __tablename__ = "geography_type"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = db.Column(db.String, nullable=False, unique=True)
    route = db.Column(db.String, nullable=True, unique=True)
    # How a single area from this library is referred to in Admin application
    name_singular = db.Column(db.String, nullable=True, unique=True)
    display_order = db.Column(db.Integer, nullable=True)
    versions = db.relationship("GeographyVersion", back_populates="geography_type")

    labels = db.relationship(
        "GeographyTypeLabel",
        lazy="selectin",
    )

    def serialize(self):
        return {"id": self.id, "name": self.name, "route": self.route, "name_singular": self.name_singular}


class GeographyVersion(db.Model):
    __tablename__ = "geography_version"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    geography_type_id = db.Column(UUID(as_uuid=True), db.ForeignKey("geography_type.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now())
    version = db.Column(db.String, nullable=False)
    source_url = db.Column(db.String, nullable=False)
    state = db.Column(db.String, nullable=False)

    geography_type = db.relationship("GeographyType", back_populates="versions")
    polygons = db.relationship("GeographyPolygons", back_populates="geography_version")

    def serialize(self):
        return {
            "id": self.id,
            "geography_type_id": self.geography_type_id,
            "created_at": self.created_at.strftime(DATETIME_FORMAT),
            "version": self.version,
            "source_url": self.source_url,
            "state": self.state,
        }


class GeographyPolygons(db.Model):
    __tablename__ = "geography_polygons"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    geographic_id = db.Column(
        db.String
    )  # Office for National Statistics (ONS) and Government Statistical Service (GSS) code for the area
    name = db.Column(db.String, nullable=False)
    geometry = db.Column(Geometry("GEOMETRY", srid=4326), nullable=False)
    parent_geography_id = db.Column(UUID(as_uuid=True), nullable=True)
    geography_version_id = db.Column(
        UUID(as_uuid=True),
        db.ForeignKey("geography_version.id"),
        nullable=False,
    )
    # Stores whether this area can be selected in the Admin application.
    is_selectable = db.Column(db.Boolean, nullable=False, default=False)
    area_type = db.Column(db.String, nullable=True)

    geography_version = db.relationship("GeographyVersion", back_populates="polygons")

    def serialize(self):
        return {
            # geometry_id not included as unnecessary
            "id": self.id,
            "geographic_id": self.geographic_id,
            "name": self.name,
            "geography_version_id": self.geography_version_id,
            "parent_geography_id": self.parent_geography_id,
            "is_selectable": self.is_selectable,
        }


class GeographyTypeLabel(db.Model):
    __tablename__ = "geography_type_label"

    id = db.Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    geography_type_id = db.Column(
        UUID(as_uuid=True),
        db.ForeignKey("geography_type.id"),
        nullable=False,
    )

    fieldname = db.Column(db.Text, nullable=False)
    fieldvalue = db.Column(db.Text, nullable=False)
    level = db.Column(db.Integer, nullable=False)

    __table_args__ = (
        db.UniqueConstraint(
            "geography_type_id",
            "fieldname",
            "level",
            name="uq_geography_type_label_type_fieldname_level",
        ),
    )

    def serialize(self):
        return {
            "id": str(self.id),
            "geography_type_id": str(self.geography_type_id),
            "fieldname": self.fieldname,
            "fieldvalue": self.fieldvalue,
            "level": self.level,
        }
