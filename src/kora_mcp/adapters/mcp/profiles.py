"""Connection defaults, never credentials or permission to access a host."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    name: str
    endpoint: str
    auth_type: str
    scopes: tuple[str, ...]
    issuer: str
    oauth_origin: str


PROFILES = {
    "futu": Profile("富途", "https://mcp.futunn.com/mcp", "oauth2", ("quote:read",),
                    "https://mcp.futunn.com", "https://webapi.futunn.com"),
    "tushare": Profile("Tushare", "https://api.tushare.pro/mcp/", "query_token", ("mcp:tools",),
                       "https://tushare.pro", "https://tushare.pro"),
}
