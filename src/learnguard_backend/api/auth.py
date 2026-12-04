"""Password authentication, expiring JWTs and request-scoped audit identity."""
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets
from jose import JWTError, jwt
from learnguard_backend.db.models import UserRecord

current_user: ContextVar[UserRecord | None] = ContextVar('learnguard_user', default=None)
ITERATIONS = 600_000

def hash_password(password: str) -> str:
    if len(password) < 12:
        raise ValueError('password_must_have_at_least_12_characters')
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), ITERATIONS).hex()
    return f'pbkdf2_sha256${ITERATIONS}${salt}${digest}'

def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, rounds, salt, expected = encoded.split('$')
        if scheme != 'pbkdf2_sha256' or not 100_000 <= int(rounds) <= 2_000_000:
            return False
        actual = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), int(rounds)).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False

class AuthenticationService:
    def __init__(self, users, secret: str, ttl_minutes: int = 60):
        if len(secret) < 32 or ttl_minutes <= 0:
            raise ValueError('auth_requires_jwt_secret_at_least_32_characters_and_positive_ttl')
        self.users, self.secret, self.ttl = users, secret, ttl_minutes
        self._dummy_hash = hash_password(secrets.token_urlsafe(24))

    def authenticate(self, email: str, password: str) -> UserRecord:
        user = self.users.get_by_email(email.strip().lower())
        valid = verify_password(password, user.password_hash if user else self._dummy_hash)
        if not valid or user is None or not user.active or user.role not in {'advisor', 'admin'}:
            raise ValueError('invalid_credentials')
        return user

    def create_access_token(self, user: UserRecord) -> str:
        now = datetime.now(timezone.utc)
        return jwt.encode({'sub': str(user.user_id), 'iat': now,
            'exp': now + timedelta(minutes=self.ttl), 'iss': 'learnguard', 'aud': 'learnguard-api'},
            self.secret, algorithm='HS256')

    def require_role(self, token: str, allowed_roles: set[str]) -> UserRecord:
        try:
            claims = jwt.decode(token, self.secret, algorithms=['HS256'],
                issuer='learnguard', audience='learnguard-api', options={'require_exp': True, 'require_sub': True})
            user = self.users.get_by_id(int(claims['sub']))
        except (JWTError, ValueError, KeyError, TypeError) as exc:
            raise ValueError('invalid_or_expired_token') from exc
        if user is None or not user.active:
            raise ValueError('invalid_or_expired_token')
        if user.role not in allowed_roles:
            raise PermissionError('role_not_allowed')
        return user

def main():
    import argparse
    import getpass
    from learnguard_backend.db.repository import SQLUserRepository
    from learnguard_backend.db.session import get_session_factory
    from learnguard_backend.settings import BackendSettings
    parser = argparse.ArgumentParser(description='Create a LearnGuard advisor/admin account')
    parser.add_argument('--email', required=True)
    parser.add_argument('--name', required=True)
    parser.add_argument('--role', choices=['advisor', 'admin'], default='advisor')
    args = parser.parse_args()
    password = getpass.getpass('Password (minimum 12 characters): ')
    if password != getpass.getpass('Confirm password: '):
        parser.error('passwords do not match')
    repo = SQLUserRepository(get_session_factory(BackendSettings.from_environment()))
    repo.create(UserRecord(None, args.email.strip().lower(), args.name, args.role, hash_password(password)))
    print('Account created.')

if __name__ == '__main__':
    main()
