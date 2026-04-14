"""Generates an authorized-user Google Drive credentials file.

This utility takes the OAuth client JSON downloaded from Google Cloud
Console (desktop-app credentials), opens a local loopback callback, guides
the user through browser consent, exchanges the authorization code for a
refresh token, and writes a minimal ``gdrive_credentials.json`` file that
the bot can use directly.
"""

import argparse
import asyncio
import base64
import hashlib
import json
import secrets
from pathlib import Path
from typing import TypedDict
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

from utils.fileio import read_text, write_text

_DEFAULT_SCOPE: str = "https://www.googleapis.com/auth/drive"
_DEFAULT_BIND_HOST: str = "127.0.0.1"
_DEFAULT_PORT: int = 53682
_AUTH_TIMEOUT_SECONDS: int = 300


class _OAuthClientConfig(TypedDict):
    """Normalized OAuth client configuration loaded from Google JSON."""

    client_id: str
    client_secret: str
    auth_uri: str
    token_uri: str


class _TokenResponse(TypedDict, total=False):
    """Relevant fields returned by Google's token endpoint."""

    access_token: str
    expires_in: int
    refresh_token: str
    scope: str
    token_type: str


class _AuthorizedUserCredentials(TypedDict):
    """Authorized-user credentials format consumed by the bot."""

    type: str
    client_id: str
    client_secret: str
    refresh_token: str
    token_uri: str


def _require_non_empty_str(data: dict[str, object], field_name: str, label: str) -> str:
    """Returns a required non-empty string from a JSON object.

    Args:
        data: Parsed JSON object.
        field_name: Required key name.
        label: Human-readable object label used in error messages.

    Returns:
        The requested string value.

    Raises:
        ValueError: When the field is missing or empty.
    """
    value = data.get(field_name)
    if isinstance(value, str) and value:
        return value
    raise ValueError(f"{label} is missing required field '{field_name}'.")


def _extract_oauth_client_config(raw_config: dict[str, object]) -> _OAuthClientConfig:
    """Extracts the OAuth client section from Google Cloud credentials JSON.

    Args:
        raw_config: Parsed JSON object loaded from Google Cloud credentials.

    Returns:
        A normalized OAuth client configuration.

    Raises:
        ValueError: When the JSON does not contain a supported OAuth client.
    """
    installed = raw_config.get("installed")
    web_client = raw_config.get("web")

    client_section: dict[str, object] | None = None
    if isinstance(installed, dict):
        client_section = installed
    elif isinstance(web_client, dict):
        client_section = web_client

    if client_section is None:
        raise ValueError(
            "The input file must be a Google OAuth client JSON containing an "
            "'installed' or 'web' section."
        )

    return _OAuthClientConfig(
        client_id=_require_non_empty_str(client_section, "client_id", "OAuth client config"),
        client_secret=_require_non_empty_str(
            client_section,
            "client_secret",
            "OAuth client config",
        ),
        auth_uri=_require_non_empty_str(client_section, "auth_uri", "OAuth client config"),
        token_uri=_require_non_empty_str(client_section, "token_uri", "OAuth client config"),
    )


def _build_pkce_pair() -> tuple[str, str]:
    """Builds a PKCE verifier and corresponding SHA-256 challenge.

    Returns:
        A tuple of ``(code_verifier, code_challenge)``.
    """
    verifier = secrets.token_urlsafe(64)
    challenge_digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(challenge_digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _build_authorization_url(
    client_config: _OAuthClientConfig,
    *,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    scope: str,
) -> str:
    """Builds the Google authorization URL for the browser consent step.

    Args:
        client_config: Normalized OAuth client configuration.
        redirect_uri: Loopback redirect URI served by this script.
        state: CSRF token echoed back by Google.
        code_challenge: PKCE code challenge derived from the verifier.
        scope: OAuth scope to request.

    Returns:
        The full browser URL for the consent step.
    """
    query = urlencode(
        {
            "client_id": client_config["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scope,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{client_config['auth_uri']}?{query}"


async def _start_callback_server(
    bind_host: str,
    port: int,
    expected_state: str,
) -> tuple[web.AppRunner, asyncio.Future[str]]:
    """Starts the local loopback callback server for OAuth completion.

    Args:
        bind_host: Loopback host to bind.
        port: TCP port to listen on.
        expected_state: CSRF token that must match the callback.

    Returns:
        A tuple of ``(runner, authorization_code_future)``.
    """
    loop = asyncio.get_running_loop()
    code_future: asyncio.Future[str] = loop.create_future()

    async def _handle_callback(request: web.Request) -> web.Response:
        error_param = request.query.get("error")
        if error_param is not None:
            if not code_future.done():
                code_future.set_exception(RuntimeError(f"Google returned an error: {error_param}"))
            return web.Response(
                text="Authorization failed. You can close this tab and return to the terminal.",
                content_type="text/plain",
            )

        state_param = request.query.get("state")
        if state_param != expected_state:
            if not code_future.done():
                code_future.set_exception(RuntimeError("State mismatch during OAuth callback."))
            return web.Response(
                text="State mismatch. You can close this tab and return to the terminal.",
                content_type="text/plain",
                status=400,
            )

        code_param = request.query.get("code")
        if code_param is None:
            if not code_future.done():
                code_future.set_exception(RuntimeError("Google callback did not include a code."))
            return web.Response(
                text=(
                    "Missing authorization code. You can close this tab and return to the terminal."
                ),
                content_type="text/plain",
                status=400,
            )

        if not code_future.done():
            code_future.set_result(code_param)

        return web.Response(
            text="Authorization successful. You can close this tab and return to the terminal.",
            content_type="text/plain",
        )

    app = web.Application()
    app.router.add_get("/", _handle_callback)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, bind_host, port)
    await site.start()
    return runner, code_future


async def _exchange_code_for_tokens(
    session: aiohttp.ClientSession,
    client_config: _OAuthClientConfig,
    *,
    code: str,
    redirect_uri: str,
    code_verifier: str,
) -> _TokenResponse:
    """Exchanges the OAuth authorization code for tokens.

    Args:
        session: Active HTTP session.
        client_config: Normalized OAuth client configuration.
        code: Authorization code received on the callback.
        redirect_uri: Same redirect URI used in the authorization step.
        code_verifier: PKCE verifier paired with the challenge.

    Returns:
        Parsed token response from Google.

    Raises:
        RuntimeError: When Google rejects the token exchange.
    """
    async with session.post(
        client_config["token_uri"],
        data={
            "code": code,
            "client_id": client_config["client_id"],
            "client_secret": client_config["client_secret"],
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": code_verifier,
        },
        timeout=aiohttp.ClientTimeout(total=30),
    ) as response:
        if response.status != 200:
            body = await response.text()
            raise RuntimeError(f"Token exchange failed ({response.status}): {body[:300]}")

        payload = await response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("Token exchange returned an unexpected response payload.")

    token_response: _TokenResponse = {}
    for key in ("access_token", "refresh_token", "scope", "token_type"):
        value = payload.get(key)
        if isinstance(value, str):
            token_response[key] = value

    expires_in = payload.get("expires_in")
    if isinstance(expires_in, int):
        token_response["expires_in"] = expires_in

    return token_response


async def _generate_credentials_file(
    input_path: Path,
    output_path: Path,
    *,
    bind_host: str,
    port: int,
    scope: str,
) -> None:
    """Runs the full OAuth flow and writes the bot-ready credentials JSON.

    Args:
        input_path: Path to Google Cloud's OAuth client JSON.
        output_path: Destination path for the authorized-user JSON.
        bind_host: Loopback interface to bind for the callback.
        port: Callback port to listen on.
        scope: Drive scope to request.

    Returns:
        None
    """
    raw_input = json.loads(await read_text(input_path))
    if not isinstance(raw_input, dict):
        raise ValueError("The input credentials file must contain a JSON object.")

    client_config = _extract_oauth_client_config(raw_input)
    redirect_uri = f"http://{bind_host}:{port}/"
    state = secrets.token_urlsafe(24)
    code_verifier, code_challenge = _build_pkce_pair()

    runner, code_future = await _start_callback_server(bind_host, port, state)
    try:
        auth_url = _build_authorization_url(
            client_config,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=code_challenge,
            scope=scope,
        )

        print("Open this URL in your browser and approve access:\n")
        print(auth_url)
        print("\nWaiting for Google to redirect back to the local callback...")

        authorization_code = await asyncio.wait_for(code_future, timeout=_AUTH_TIMEOUT_SECONDS)

        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            token_response = await _exchange_code_for_tokens(
                session,
                client_config,
                code=authorization_code,
                redirect_uri=redirect_uri,
                code_verifier=code_verifier,
            )
    finally:
        await runner.cleanup()

    refresh_token = token_response.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise RuntimeError(
            "Google did not return a refresh token. Try again and make sure the script requests "
            "consent on a fresh run."
        )

    output_payload = _AuthorizedUserCredentials(
        type="authorized_user",
        client_id=client_config["client_id"],
        client_secret=client_config["client_secret"],
        refresh_token=refresh_token,
        token_uri=client_config["token_uri"],
    )
    await write_text(output_path, json.dumps(output_payload, indent=2) + "\n")

    print(f"\nSaved authorized-user credentials to: {output_path}")
    print("You can now point [gdrive].credentials_file in config.toml to this file.")


def _parse_args() -> argparse.Namespace:
    """Parses command-line arguments for the credential generator.

    Returns:
        Parsed CLI namespace.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Generate a bot-ready gdrive_credentials.json from a Google Cloud "
            "OAuth client credentials.json file."
        )
    )
    parser.add_argument(
        "input",
        nargs="?",
        default="credentials.json",
        help="Path to the Google Cloud OAuth client JSON file. Defaults to credentials.json.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="gdrive_credentials.json",
        help=(
            "Path to write the authorized-user credentials JSON. "
            "Defaults to gdrive_credentials.json."
        ),
    )
    parser.add_argument(
        "--host",
        default=_DEFAULT_BIND_HOST,
        help=f"Loopback host for the OAuth callback. Defaults to {_DEFAULT_BIND_HOST}.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_DEFAULT_PORT,
        help=f"Loopback port for the OAuth callback. Defaults to {_DEFAULT_PORT}.",
    )
    parser.add_argument(
        "--scope",
        default=_DEFAULT_SCOPE,
        help=f"OAuth scope to request. Defaults to {_DEFAULT_SCOPE}.",
    )
    return parser.parse_args()


async def _async_main() -> int:
    """Runs the CLI entrypoint asynchronously.

    Returns:
        Process exit code.
    """
    args = _parse_args()

    try:
        await _generate_credentials_file(
            Path(args.input).resolve(),
            Path(args.output).resolve(),
            bind_host=args.host,
            port=args.port,
            scope=args.scope,
        )
    except TimeoutError:
        print("Timed out waiting for the Google OAuth callback.")
        return 1
    except Exception as exc:
        print(f"Failed to generate credentials: {exc}")
        return 1

    return 0


def main() -> None:
    """Runs the CLI entrypoint."""
    raise SystemExit(asyncio.run(_async_main()))


if __name__ == "__main__":
    main()
