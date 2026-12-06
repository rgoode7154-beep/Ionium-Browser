# DogeyBrowser

DogeyBrowser runs as a local website and uses the LinuxServer Chromium
container for real browsing, video, and audio. The web controls provide tabs,
navigation, DOM erasing, auto-scroll, history, downloads, an encrypted password
CSV vault, and Doge AI.

## Start

From the project root, run:

```sh
docker compose up -d --build
```

Open [http://localhost:5000](http://localhost:5000). Get the local login token
from the web service logs:

```sh
docker compose logs web
```

Look for `Web access token`. App data (including history and encrypted vault
data) is stored in the ignored `BrowserData/` directory; the Chromium profile
is kept in the `chromium_config` Docker volume. Chromium downloads are
available in the Downloads panel.

The web app and Chromium ports bind to loopback only. Do not change their port
bindings or expose the Chromium desktop port (`3000`/`3001`) publicly: that
service has no separate login and provides access to the browser session.
In Codespaces, forward ports `5000` and `3000` with **Private** visibility; do
not make either port public.

For Doge AI, run Ollama on the host with `ollama run llama3.2`. The website
reports an error if Ollama or live search is unavailable.

The password CSV vault is encrypted with a passphrase you provide. Keep that
passphrase safe; it cannot be recovered. The old desktop-only executable export
and native file dialogs are replaced by browser downloads and file uploads.

## License

DogeyBrowser is distributed under the project-specific terms in [LICENSE](./LICENSE).