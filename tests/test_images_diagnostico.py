"""A5: diagnostico (screenshot + HTML + botones) cuando falla 'Guardar POST'."""
import pytest

from src.scrapers import images


class _Botones:
    def __init__(self, textos):
        self._t = textos

    async def all_inner_texts(self):
        return self._t


class _Page:
    def __init__(self, fallar_screenshot=False, botones=("Compartir", " Guardar ")):
        self.fallar = fallar_screenshot
        self.botones = list(botones)

    async def screenshot(self, path):
        if self.fallar:
            raise RuntimeError("sin pantalla")
        open(path, "wb").write(b"png")

    async def content(self):
        return "<html>" + "x" * 300_000 + "</html>"

    def get_by_role(self, rol):
        assert rol == "button"
        return _Botones(self.botones)


@pytest.mark.asyncio
async def test_guarda_png_html_y_resume_botones(tmp_path):
    res = await images._guardar_diagnostico(_Page(), tmp_path)
    assert "botones=['Compartir', 'Guardar']" in res and "diag=captura_" in res
    assert len(list(tmp_path.glob("*.png"))) == 1
    html = next(tmp_path.glob("*.html")).read_text(encoding="utf-8")
    assert len(html) == 200_000  # truncado


@pytest.mark.asyncio
async def test_fallo_del_screenshot_no_impide_el_html(tmp_path):
    res = await images._guardar_diagnostico(_Page(fallar_screenshot=True), tmp_path)
    assert "diag=" in res and not list(tmp_path.glob("*.png"))
    assert len(list(tmp_path.glob("*.html"))) == 1


@pytest.mark.asyncio
async def test_nunca_lanza_aunque_la_pagina_este_rota(tmp_path):
    res = await images._guardar_diagnostico(object(), tmp_path)
    assert res.startswith("sin diagnostico")


def test_poda_deja_solo_los_ultimos(tmp_path):
    for i in range(8):
        (tmp_path / f"captura_20261204_00000{i}.png").write_bytes(b"x")
        (tmp_path / f"captura_20261204_00000{i}.html").write_text("x")
    images._podar_diagnosticos(tmp_path, keep=3)
    restantes = sorted({f.stem for f in tmp_path.glob("captura_*")})
    assert restantes == [f"captura_20261204_00000{i}" for i in (5, 6, 7)]
    assert len(list(tmp_path.iterdir())) == 6  # png + html de cada uno
