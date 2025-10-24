import re


PROXY_RE = re.compile(
    r"^(?P<login>[^:@]+):(?P<password>[^:@]+)@"
    r"(?P<host>(?:[a-zA-Z0-9.-]+|\d{1,3}(?:\.\d{1,3}){3})):"
    r"(?P<port>\d{2,5})$"
)