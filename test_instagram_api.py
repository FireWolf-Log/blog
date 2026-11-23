"""Fill in TOKEN locally, then run: python3 test_instagram_api.py."""

from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


TOKEN = ""
URL = "https://graph.instagram.com/me?fields=id"


def main():
    token = TOKEN.strip()
    if not token:
        print("Fill in TOKEN in this file before running the test.")
        return 1

    request = Request(URL)
    request.add_unredirected_header("Authorization", f"Bearer {token}")

    try:
        with urlopen(request, timeout=15) as response:
            print(f"Instagram API responded with HTTP {response.status}.")
    except HTTPError as error:
        print(f"Instagram API test failed (HTTP {error.code}).")
        return 1
    except (URLError, TimeoutError):
        print("Could not connect to the Instagram API.")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
