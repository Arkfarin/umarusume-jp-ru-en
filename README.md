<div align="center">

**English** | [Русский](README_RU.md)

</div>

# UmaMusume JP Russian + English translations

This repository builds two Hachimi / Hachimi Edge translation channels for the Japanese version of _Umamusume: Pretty Derby_. Both channels use UmaTL's Japanese English pack as a fallback.

## Translation channels

| Name                       | Branch               | Description                                                                                              |
| -------------------------- | -------------------- | -------------------------------------------------------------------------------------------------------- |
| Рус + Англ (Основной)      | `release`            | Official `umarusume-jp` Russian translations overlaid on UmaTL (JP) whenever the JP source is available. |
| Рус + Англ (Портированный) | `unpolished-release` | A continuously automated port of UmaRUsume Global Russian translations to JP, overlaid on UmaTL (JP).    |

## Sources and disclaimer

Russian translations are sourced from the [UmaRUsume Telegram channel](https://t.me/umaRUsume); the English fallback comes from [UmaTL's Hachimi English project](https://github.com/UmaTL/hachimi-tl-en), and key mapping between Global and JP in the ported channel relies on [Umachimi-ID (JP)](https://github.com/Xmatography/umachimi-id) and [Umachimi-ID (Global)](https://github.com/1kazuu/umachimi-id-glb). This is an independent, fan-made automation for the Russian-speaking community and is not affiliated with, endorsed by, or an official project of UmaRUsume, UmaTL, or Umachimi-ID. English text is a fallback for untranslated content, for users who can read English when needed.

The channel metadata is in [`meta.json`](meta.json). Sources are checked and built daily at **08:00 UTC+6 (02:00 UTC)**.

## Install with Hachimi or Hachimi Edge

1. Install and launch Hachimi or Hachimi Edge for the Japanese version of the game.
2. Open the loader's translation management screen and add this metadata URL: `https://raw.githubusercontent.com/Arkfarin/umarusume-jp-ru-en/main/meta.json`.
3. Refresh the translation list. The metadata provides both channels: **Рус + Англ (Основной)** and **Рус + Англ (Портированный)**.
4. Select the channel you want and download/install it.
5. Enable the translation in the loader and restart or reload the game if prompted.

Choose the main channel for the JP-specific Russian source with English fallback. Choose the ported channel to receive Global Russian text automatically mapped onto JP assets.

## Build configuration

GitHub Actions builds each mode independently. The builder caches BLAKE3-verified assets, tracks upstream manifest changes, and publishes each generated Hachimi pack to its corresponding branch as a single-commit force-push.

To run a build locally, install [uv](https://docs.astral.sh/uv/), run `uv sync --locked --no-install-project`, then use `uv run --no-sync python scripts/build_localization.py --mode jp` or `uv run --no-sync python scripts/build_localization.py --mode gl-port`. Ruff is included in the development dependency group and can be run with `uv run --no-sync ruff check .`.

