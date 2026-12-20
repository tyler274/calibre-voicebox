# Send to Voicebox for Calibre

Create a chaptered M4B audiobook and attach it to the selected Calibre book without replacing the original ebook.

## Install the plugin

1. Start Voicebox at `127.0.0.1:17493` and configure a narrator profile. The plugin sends the selected text to this local server.
2. Install Calibre 7 or later. Make `ffmpeg` and `ffprobe` available on Calibre's `PATH`.
3. Download [Send to Voicebox.zip](integrations/calibre/Send%20to%20Voicebox.zip). Keep the ZIP intact.
4. In Calibre, open **Preferences > Plugins > Load plugin from file**. Select the ZIP and restart Calibre.
5. If the Aha icon is missing, add **Send to Voicebox** under **Preferences > Toolbars & menus**.
6. Select one book and click **Send to Voicebox**. Choose a narrator, uncheck unwanted sections, and preview a passage before starting the audiobook.

## Get the optional Voicebox source

Skip this step if Voicebox is already running. From the repository root, run `git submodule update --init vendor/voicebox`. Follow the [upstream setup instructions](vendor/voicebox/README.md) in the checkout.

The submodule pins [Voicebox at 3448b18](https://github.com/jamiepine/voicebox/tree/3448b18eb769349bf64a1e54737aa368a1446678). Its [upstream license](https://github.com/jamiepine/voicebox/blob/3448b18eb769349bf64a1e54737aa368a1446678/LICENSE) applies. The plugin ZIP excludes Voicebox and model weights.

## Enable local OCR for scanned PDFs

Install `uv`. On Linux or macOS, run these commands once, then reopen the book:

```sh
uv venv --python 3.12 "$HOME/.local/share/voicebox-ocr"
uv pip install --python "$HOME/.local/share/voicebox-ocr/bin/python" rapidocr==3.10.1 onnxruntime==1.23.2 pymupdf==1.26.7
```

In Windows PowerShell, replace `bin/python` with `Scripts/python.exe`. Without OCR, the plugin can read embedded PDF text but may miss scanned pages. PDF input requires Qt PDF. The standalone Calibre 9.17.0 Linux download lacked `libQt6Pdf.so.6` in testing. CI uses the Nixpkgs build with Qt PDF.

## Build and test the ZIP

Run `python3 integrations/calibre/tests/verify.py` from the repository root to check the shipped ZIP without overwriting it. The verifier compares every entry with a clean build, installs the ZIP into a temporary Calibre configuration and runs the offscreen suite with generated books and a mock speech server. CI installs the OCR environment above and fails on skipped offline tests. The separate live test requires `VOICEBOX_SAMPLE_DIR` and local services. CI does not measure voice quality or run live models.

To rebuild the ZIP after editing the plugin and test it manually, run these commands in a POSIX shell:

```sh
cd integrations/calibre
export CALIBRE_CONFIG_DIRECTORY="$(mktemp -d)" QT_QPA_PLATFORM=offscreen
calibre-debug -e package.py
calibre-customize -a 'Send to Voicebox.zip'
calibre-debug -e tests/smoke.py
```
