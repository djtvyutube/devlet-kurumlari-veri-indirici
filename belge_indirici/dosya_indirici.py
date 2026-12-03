"""
Kamu Kurumları Belge ve PDF Rapor İndirici

Sayıştay ve diğer kamu sitelerindeki kategori/rapor sayfalarını tarayarak
PDF dosyalarını, detay sayfasının ham HTML kaynağını ve hiçbir metin temizliği
veya tahmini (uydurma) alan eklemeden ham sayfa/HTTP bilgilerini içeren
metadata JSON kayıtlarını indirir.
"""

import argparse
from collections import deque
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import shutil
import sys
import time
import traceback
from typing import Optional, Dict, Any, List, Tuple
from html.parser import HTMLParser
import urllib.error
import urllib.parse
import urllib.request

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from ortak_izleme import IlerlemeIzleyici, log_dosyasi_bagla
try:
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.common.by import By
    SELENIUM_AVAILABLE = True
except ImportError:
    webdriver = None
    Options = None
    By = None
    SELENIUM_AVAILABLE = False


VARSAYILAN_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}


class _HamHtmlVeriVeLinkAyristirici(HTMLParser):
    """Sunucudan gelen ham HTML içindeki sayfa metadatasını (title, meta, time, h1-h3) ve içerik linklerini (nav/header/footer hariç) çıkarır."""
    NAV_TAGS = {"nav", "header", "footer"}
    NAV_KEYWORDS = (
        "navbar", "header", "footer", "top-bar", "topbar",
        "site-header", "site-footer", "main-menu", "menu", "navigation", "breadcrumb"
    )
    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img",
        "input", "link", "meta", "param", "source", "track", "wbr"
    }

    def __init__(self):
        super().__init__()
        self.stack: List[Tuple[str, bool]] = []
        self.in_a = False
        self.current_href: Optional[str] = None
        self.current_title: Optional[str] = None
        self.current_type: Optional[str] = None
        self.current_download: Optional[str] = None
        self.current_text_parts: List[str] = []
        self.links: List[Dict[str, Optional[str]]] = []

        self.in_title = False
        self.title_parts: List[str] = []
        self.meta_tags: List[Dict[str, Optional[str]]] = []
        self.in_time = False
        self.current_time_dt: Optional[str] = None
        self.current_time_parts: List[str] = []
        self.time_elements: List[Dict[str, Optional[str]]] = []
        self.active_heading: Optional[str] = None
        self.heading_parts: List[str] = []
        self.headings: Dict[str, List[str]] = {"h1": [], "h2": [], "h3": []}

    def _is_nav_context(self) -> bool:
        return any(is_nav for _, is_nav in self.stack)

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]):
        tag_l = tag.lower()
        attr_dict = {k.lower(): (v or "") for k, v in attrs if k}
        cls_id = f"{attr_dict.get('class', '')} {attr_dict.get('id', '')} {attr_dict.get('role', '')}".lower()
        is_nav = (tag_l in self.NAV_TAGS) or any(kw in cls_id for kw in self.NAV_KEYWORDS)
        if tag_l not in self.VOID_TAGS:
            self.stack.append((tag_l, is_nav))

        if tag_l == "title":
            self.in_title = True
        elif tag_l == "meta":
            m_info = {}
            for k in ("name", "property", "http-equiv", "content", "charset"):
                if k in attr_dict and attr_dict[k]:
                    m_info[k] = attr_dict[k]
            if m_info:
                self.meta_tags.append(m_info)
        elif tag_l == "time":
            self.in_time = True
            self.current_time_dt = attr_dict.get("datetime") or None
            self.current_time_parts = []
        elif tag_l in ("h1", "h2", "h3"):
            self.active_heading = tag_l
            self.heading_parts = []

        if tag_l == "a" and not self._is_nav_context():
            self.in_a = True
            self.current_href = attr_dict.get("href")
            self.current_title = attr_dict.get("title") or None
            self.current_type = attr_dict.get("type") or None
            self.current_download = attr_dict["download"] if "download" in attr_dict else None
            self.current_text_parts = []

    def handle_endtag(self, tag: str):
        tag_l = tag.lower()
        if tag_l == "title":
            self.in_title = False
        elif tag_l == "time" and self.in_time:
            self.time_elements.append({
                "datetime": self.current_time_dt,
                "text": "".join(self.current_time_parts).strip()
            })
            self.in_time = False
        elif tag_l == self.active_heading and self.active_heading:
            txt = "".join(self.heading_parts).strip()
            if txt:
                self.headings[self.active_heading].append(txt)
            self.active_heading = None

        if tag_l == "a" and self.in_a:
            if self.current_href:
                self.links.append({
                    "href": self.current_href,
                    "text": "".join(self.current_text_parts).strip(),
                    "title": self.current_title,
                    "type": self.current_type,
                    "download": self.current_download,
                })
            self.in_a = False
            self.current_href = None

        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag_l:
                self.stack.pop(i)
                break

    def handle_data(self, data: str):
        if self.in_title:
            self.title_parts.append(data)
        if self.in_time:
            self.current_time_parts.append(data)
        if self.active_heading:
            self.heading_parts.append(data)
        if self.in_a:
            self.current_text_parts.append(data)


class _SozlukLinkAdaptoru:
    """HTMLParser'dan çıkan sözlük linkini Selenium WebElement arayüzüyle uyumlu hale getirir."""
    def __init__(self, data: Dict[str, Optional[str]]):
        self._data = data
        self.text = data.get("text") or ""

    def get_attribute(self, name: str) -> Optional[str]:
        return self._data.get(name)


def ham_htmlden_veri_ve_linkleri_cikar(raw_html: Any) -> Tuple[Dict[str, Any], List[_SozlukLinkAdaptoru]]:
    parser = _HamHtmlVeriVeLinkAyristirici()
    if raw_html:
        html_text = raw_html.decode("utf-8", errors="replace") if isinstance(raw_html, bytes) else str(raw_html)
        try:
            parser.feed(html_text)
        except Exception:
            pass
    meta = {
        "document_title": "".join(parser.title_parts).strip(),
        "html_meta_tags": parser.meta_tags,
        "html_time_elements": parser.time_elements,
        "html_headings": parser.headings,
    }
    return meta, [_SozlukLinkAdaptoru(item) for item in parser.links]


def ham_htmlden_icerik_linklerini_cikar(raw_html: str) -> List[_SozlukLinkAdaptoru]:
    _, links = ham_htmlden_veri_ve_linkleri_cikar(raw_html)
    return links


def slug_baslik_coz(url: str) -> str:
    if not url:
        return ""
    path = urllib.parse.urlparse(url).path.strip("/")
    if not path:
        return ""
    son_parca = urllib.parse.unquote(path.split("/")[-1])
    son_parca = re.sub(r"^\d+-", "", son_parca)
    return son_parca


def dosya_adi_etiketi_temizle(metin: str, maks_uzunluk: int = 55) -> str:
    if not metin:
        return ""
    temiz = str(metin).strip()
    temiz = re.sub(r'[\\/*?:"<>|\[\]\r\n\t]+', "", temiz)
    temiz = re.sub(r"[\s\-]+", "_", temiz).strip("._")
    if len(temiz) > maks_uzunluk:
        temiz = temiz[:maks_uzunluk].rstrip("._")
    return temiz


def deterministik_dosya_adi_olustur(orijinal_dosya_adi: str, pdf_url: str, pdf_kayit: Dict[str, Any]) -> str:
    kok, uzanti = os.path.splitext(orijinal_dosya_adi)
    if not uzanti or uzanti.lower() != ".pdf":
        uzanti = ".pdf"

    kurum_raw = (pdf_kayit.get("kaynak_domain") or "").replace("www.", "")
    kurum_etiket = dosya_adi_etiketi_temizle(kurum_raw, maks_uzunluk=30)

    kategori_raw = pdf_kayit.get("kategori_adi") or "Rapor"
    kategori_etiket = dosya_adi_etiketi_temizle(kategori_raw, maks_uzunluk=45)

    url_hash = hashlib.sha256(pdf_url.encode("utf-8", errors="replace")).hexdigest()[:8]

    etiket_parcalari = [p for p in (kurum_etiket, kategori_etiket, url_hash) if p]
    kategori_eki = "__[" + "__".join(etiket_parcalari) + "]"

    temiz_kok = dosya_adi_etiketi_temizle(kok, maks_uzunluk=70) or "belge"
    return f"{temiz_kok}{kategori_eki}{uzanti}"


def pdf_dosya_adlarini_hesapla(pdf_kayit: Dict[str, Any]) -> Tuple[str, str]:
    pdf_url = pdf_kayit["pdf_indirme_url"]
    raw_filename = urllib.parse.unquote(os.path.basename(urllib.parse.urlparse(pdf_url).path))
    raw_filename = re.sub(r'[\\/*?:"<>|\r\n\t]+', "_", raw_filename).strip()

    if not raw_filename or not raw_filename.lower().endswith(".pdf"):
        aday_isim = slug_baslik_coz(pdf_url) or slug_baslik_coz(pdf_kayit.get("rapor_detay_sayfasi_url", ""))
        aday_isim = re.sub(r'[\\/*?:"<>|\s]+', "_", aday_isim).strip("_")
        raw_filename = f"{aday_isim or 'rapor'}.pdf"

    orijinal_dosya_adi = raw_filename
    filename = deterministik_dosya_adi_olustur(orijinal_dosya_adi, pdf_url, pdf_kayit)
    return orijinal_dosya_adi, filename


def kaynak_html_diske_yaz(cikti_klasoru: str, filename: str, raw_html: Optional[Any]) -> Optional[str]:
    detay_html_dosya_adi = f"{filename}.source.html"
    detay_html_dosya_yolu = os.path.join(cikti_klasoru, detay_html_dosya_adi)
    if raw_html:
        try:
            tmp_html_yolu = f"{detay_html_dosya_yolu}.tmp"
            if isinstance(raw_html, bytes):
                with open(tmp_html_yolu, "wb") as hf:
                    hf.write(raw_html)
            else:
                with open(tmp_html_yolu, "w", encoding="utf-8") as hf:
                    hf.write(str(raw_html))
            os.replace(tmp_html_yolu, detay_html_dosya_yolu)
            return os.path.relpath(detay_html_dosya_yolu, cikti_klasoru).replace("\\", "/")
        except Exception as he:
            print(f"    [UYARI] Detay HTML kaynağı yazılamadı: {he}")
    if os.path.exists(detay_html_dosya_yolu):
        return os.path.relpath(detay_html_dosya_yolu, cikti_klasoru).replace("\\", "/")
    return None


def sunucu_ham_html_indir(url: str, headers: Optional[Dict[str, str]] = None) -> Optional[bytes]:
    if not url:
        return None
    istek_headers = headers or VARSAYILAN_HEADERS
    try:
        req = urllib.request.Request(url, headers=istek_headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read()
    except Exception as e:
        print(f"    [UYARI] Ham HTML doğrudan indirilemedi ({url}): {type(e).__name__}: {e}")
        return None


def ham_sayfa_verisini_cikar(driver, sayfa_url: Optional[str] = None, headers: Optional[Dict[str, str]] = None) -> Tuple[Dict[str, Any], str]:
    hedef_url = sayfa_url or getattr(driver, "current_url", None) if driver is not None else sayfa_url
    raw_html = sunucu_ham_html_indir(hedef_url, headers=headers)
    if not raw_html and driver is not None:
        try:
            raw_html = driver.page_source or ""
        except Exception:
            raw_html = ""
    raw_html = raw_html or ""

    parsed_meta, _ = ham_htmlden_veri_ve_linkleri_cikar(raw_html)
    if driver is None:
        return parsed_meta, raw_html

    try:
        sayfa_title = driver.title or parsed_meta["document_title"]
    except Exception:
        sayfa_title = parsed_meta["document_title"]

    meta_etiketleri: List[Dict[str, Optional[str]]] = []
    try:
        metas = driver.find_elements(By.TAG_NAME, "meta")
        for m in metas:
            attrs = {}
            for attr_name in ("name", "property", "http-equiv", "content", "charset"):
                val = m.get_attribute(attr_name)
                if val is not None:
                    attrs[attr_name] = val
            if attrs:
                meta_etiketleri.append(attrs)
    except Exception:
        pass
    if not meta_etiketleri:
        meta_etiketleri = parsed_meta["html_meta_tags"]

    time_etiketleri: List[Dict[str, Optional[str]]] = []
    try:
        time_elems = driver.find_elements(By.TAG_NAME, "time")
        for t_el in time_elems:
            time_etiketleri.append({
                "datetime": t_el.get_attribute("datetime"),
                "text": t_el.text
            })
    except Exception:
        pass
    if not time_etiketleri:
        time_etiketleri = parsed_meta["html_time_elements"]

    baslik_etiketleri: Dict[str, List[str]] = {"h1": [], "h2": [], "h3": []}
    for tag in ("h1", "h2", "h3"):
        try:
            elems = driver.find_elements(By.TAG_NAME, tag)
            for el in elems:
                txt = el.text
                if txt:
                    baslik_etiketleri[tag].append(txt)
        except Exception:
            pass
        if not baslik_etiketleri[tag]:
            baslik_etiketleri[tag] = parsed_meta["html_headings"].get(tag, [])

    return {
        "document_title": sayfa_title,
        "html_meta_tags": meta_etiketleri,
        "html_time_elements": time_etiketleri,
        "html_headings": baslik_etiketleri,
    }, raw_html


def navigasyon_elemani_mi(driver, link_elem) -> bool:
    if driver is None:
        return False
    try:
        return bool(driver.execute_script(
            "var el = arguments[0];"
            "if (!el || !el.closest) return false;"
            "return Boolean(el.closest('header, nav, footer, .navbar, .header, .footer, .top-bar, .topbar, .site-header, .site-footer, .main-menu, .menu, #header, #footer, #nav, #navbar'));",
            link_elem
        ))
    except Exception:
        return False


def sayfa_icerik_linklerini_getir(driver, raw_html: Optional[str] = None) -> List[Any]:
    if driver is not None:
        try:
            tum_linkler = driver.find_elements(By.TAG_NAME, "a")
            icerik_linkleri = [lnk for lnk in tum_linkler if not navigasyon_elemani_mi(driver, lnk)]
            if icerik_linkleri:
                return icerik_linkleri
        except Exception:
            pass
    if raw_html:
        return ham_htmlden_icerik_linklerini_cikar(raw_html)
    return []


def sayfa_yukle_ve_ayristir(driver, url: str, headers: Dict[str, str], bekleme_sn: float = 3.0) -> Tuple[Dict[str, Any], str, List[Any]]:
    """Sayfayı önce Selenium ile, bağlantı kesilirse doğrudan sunucu HTTP yanıtıyla yükleyip ham veri ve içerik linklerini döndürür."""
    driver_ok = False
    if driver is not None:
        try:
            driver.get(url)
            if bekleme_sn > 0:
                time.sleep(bekleme_sn)
            driver_ok = True
        except Exception:
            driver_ok = False

    if driver_ok:
        sayfa_meta, raw_html = ham_sayfa_verisini_cikar(driver, sayfa_url=url, headers=headers)
        links = sayfa_icerik_linklerini_getir(driver, raw_html=raw_html)
        return sayfa_meta, raw_html, links

    raw_html = sunucu_ham_html_indir(url, headers=headers)
    if not raw_html:
        raise RuntimeError(f"Sayfa ne tarayıcı ne de doğrudan HTTP isteğiyle alınabildi: {url}")
    sayfa_meta, links = ham_htmlden_veri_ve_linkleri_cikar(raw_html)
    return sayfa_meta, raw_html, links


def pdf_baglantisi_mi(d_link, resolved_url: str, detay_kalibi: str = "/reports/") -> bool:
    if not resolved_url:
        return False

    parsed = urllib.parse.urlparse(resolved_url)
    if parsed.scheme not in ("http", "https"):
        return False

    path_lower = urllib.parse.unquote(parsed.path or "").lower()
    query_lower = urllib.parse.unquote(parsed.query or "").lower()

    if path_lower.endswith(".pdf"):
        return True

    if ".pdf" in query_lower:
        return True

    if "/reports/download/" in path_lower or "/report/download/" in path_lower or "/download/" in path_lower:
        return True

    if detay_kalibi:
         base_kalip = detay_kalibi.strip("/")
         if base_kalip and f"/{base_kalip.lower()}/download/" in path_lower:
             return True

    try:
        type_attr = (d_link.get_attribute("type") or "").strip().lower()
        if type_attr == "application/pdf":
            return True

        download_attr = d_link.get_attribute("download")
        if download_attr is not None:
            dl_lower = download_attr.strip().lower()
            if not dl_lower or dl_lower.endswith(".pdf") or "/files/" in path_lower or "/uploads/" in path_lower:
                return True
    except Exception:
        pass

    return False


def _load_json_safe(file_path: str, default_factory) -> Any:
    if os.path.exists(file_path):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError as je:
            backup = f"{file_path}.corrupt.{int(time.time())}"
            print(f"[KRİTİK] {file_path} bozuk ({je}), yedekleniyor: {backup}")
            try:
                shutil.copy2(file_path, backup)
            except Exception:
                pass
        except Exception as e:
            print(f"[HATA] {file_path} okunamadı: {e}")
    return default_factory()


def _save_json_atomic(file_path: str, data: Any):
    try:
        tmp_path = f"{file_path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, file_path)
    except Exception as e:
        print(f"[HATA] {file_path} kaydedilemedi: {e}")


class HataKaydedici:
    def __init__(self, cikti_klasoru: str):
        self.hata_dosyasi = os.path.join(cikti_klasoru, "hata.json")

    def _oku(self) -> Dict[str, Any]:
        varsayilan = lambda: {
            "kategori_hatalari": {},
            "detay_sayfasi_hatalari": {},
            "indirme_hatalari": {},
            "kritik_hatalar": []
        }
        veri = _load_json_safe(self.hata_dosyasi, varsayilan)
        if not isinstance(veri, dict):
            return varsayilan()
        for k, v in varsayilan().items():
            if k not in veri:
                veri[k] = v
        return veri

    def _yaz(self, veri: Dict[str, Any]):
        payload = {
            "modul": "BelgeIndirici",
            "guncelleme_zamani": time.strftime("%Y-%m-%d %H:%M:%S"),
            "toplam_hata": (
                len(veri.get("kategori_hatalari", {}))
                + len(veri.get("detay_sayfasi_hatalari", {}))
                + len(veri.get("indirme_hatalari", {}))
                + len(veri.get("kritik_hatalar", []))
            ),
            "kategori_hatalari": veri.get("kategori_hatalari", {}),
            "detay_sayfasi_hatalari": veri.get("detay_sayfasi_hatalari", {}),
            "indirme_hatalari": veri.get("indirme_hatalari", {}),
            "kritik_hatalar": veri.get("kritik_hatalar", []),
        }
        _save_json_atomic(self.hata_dosyasi, payload)

    def kategori_hatasi_ekle(
        self,
        url: str,
        sayfa_no: int,
        hata_mesaji: str,
        kat_bilgi: Optional[Dict[str, Any]] = None,
        sonraki_sayfalari_tara: bool = False,
        toplam_sayfa: Optional[int] = None
    ):
        veri = self._oku()
        key = f"{url}#page={sayfa_no}"
        mevcut = veri["kategori_hatalari"].get(key, {})
        veri["kategori_hatalari"][key] = {
            "url": url,
            "sayfa_no": sayfa_no,
            "kategori_bilgisi": kat_bilgi or mevcut.get("kategori_bilgisi"),
            "sonraki_sayfalari_tara": bool(sonraki_sayfalari_tara or mevcut.get("sonraki_sayfalari_tara")),
            "toplam_sayfa": toplam_sayfa if toplam_sayfa is not None else mevcut.get("toplam_sayfa"),
            "hata_nedeni": hata_mesaji,
            "deneme_sayisi": mevcut.get("deneme_sayisi", 0) + 1,
            "son_deneme_utc": datetime.now(timezone.utc).isoformat()
        }
        self._yaz(veri)

    def kategori_hatasi_sil(self, url: str, sayfa_no: int):
        if not os.path.exists(self.hata_dosyasi):
            return
        veri = self._oku()
        key = f"{url}#page={sayfa_no}"
        if key in veri["kategori_hatalari"]:
            del veri["kategori_hatalari"][key]
            self._yaz(veri)

    def detay_hatasi_ekle(self, rapor_url: str, hata_mesaji: str, kaynak_meta: Optional[Dict[str, Any]] = None):
        veri = self._oku()
        mevcut = veri["detay_sayfasi_hatalari"].get(rapor_url, {})
        veri["detay_sayfasi_hatalari"][rapor_url] = {
            "rapor_detay_sayfasi_url": rapor_url,
            "kaynak_meta": kaynak_meta or mevcut.get("kaynak_meta"),
            "hata_nedeni": hata_mesaji,
            "deneme_sayisi": mevcut.get("deneme_sayisi", 0) + 1,
            "son_deneme_utc": datetime.now(timezone.utc).isoformat()
        }
        self._yaz(veri)

    def detay_hatasi_sil(self, rapor_url: str):
        if not os.path.exists(self.hata_dosyasi):
            return
        veri = self._oku()
        if rapor_url in veri["detay_sayfasi_hatalari"]:
            del veri["detay_sayfasi_hatalari"][rapor_url]
            self._yaz(veri)

    def indirme_hatasi_ekle(
        self,
        pdf_url: str,
        hata_mesaji: str,
        http_kodu: Optional[int],
        pdf_kayit: Dict[str, Any],
        kalici_hata: bool = False
    ):
        veri = self._oku()
        mevcut = veri["indirme_hatalari"].get(pdf_url, {})
        veri["indirme_hatalari"][pdf_url] = {
            "pdf_indirme_url": pdf_url,
            "hata_nedeni": hata_mesaji,
            "http_kodu": http_kodu,
            "kalici_hata": kalici_hata or (http_kodu == 404),
            "pdf_kayit": pdf_kayit,
            "deneme_sayisi": mevcut.get("deneme_sayisi", 0) + 1,
            "son_deneme_utc": datetime.now(timezone.utc).isoformat()
        }
        self._yaz(veri)

    def indirme_hatasi_sil(self, pdf_url: str):
        if not os.path.exists(self.hata_dosyasi):
            return
        veri = self._oku()
        if pdf_url in veri["indirme_hatalari"]:
            del veri["indirme_hatalari"][pdf_url]
            self._yaz(veri)

    def kritik_hata_ekle(self, hata_mesaji: str, iz_kaydi: str):
        veri = self._oku()
        veri["kritik_hatalar"].append({
            "hata_nedeni": hata_mesaji,
            "traceback": iz_kaydi,
            "zaman_utc": datetime.now(timezone.utc).isoformat()
        })
        self._yaz(veri)


def katalog_guncelle(cikti_klasoru: str, yeni_metadatalar: List[Dict[str, Any]], taranan_urller: List[str]):
    katalog_yolu = os.path.join(cikti_klasoru, "indirilen_dosyalar_metadata.json")
    mevcut_katalog = _load_json_safe(katalog_yolu, lambda: {})
    if not isinstance(mevcut_katalog, dict):
        mevcut_katalog = {}

    dosyalar_by_key: Dict[str, Dict[str, Any]] = {}

    for item in mevcut_katalog.get("dosyalar", []):
        if isinstance(item, dict):
            k = item.get("nereden_geldi", {}).get("pdf_indirme_url") or item.get("dosya_adi")
            if k:
                dosyalar_by_key[k] = item

    if os.path.exists(cikti_klasoru):
        for fname in os.listdir(cikti_klasoru):
            if fname.endswith(".metadata.json") and fname != "indirilen_dosyalar_metadata.json":
                m_path = os.path.join(cikti_klasoru, fname)
                try:
                    with open(m_path, "r", encoding="utf-8") as mf:
                        m_obj = json.load(mf)
                    if isinstance(m_obj, dict):
                        k = m_obj.get("nereden_geldi", {}).get("pdf_indirme_url") or m_obj.get("dosya_adi")
                        if k:
                            dosyalar_by_key[k] = m_obj
                except Exception:
                    pass

    for item in yeni_metadatalar:
        if isinstance(item, dict):
            k = item.get("nereden_geldi", {}).get("pdf_indirme_url") or item.get("dosya_adi")
            if k:
                dosyalar_by_key[k] = item

    onceki_urller = mevcut_katalog.get("taranan_ana_urller", [])
    birlesik_urller = list(dict.fromkeys((onceki_urller if isinstance(onceki_urller, list) else []) + list(taranan_urller)))

    tum_liste = list(dosyalar_by_key.values())
    guncel_katalog = {
        "toplam_indirilen_dosya": len(tum_liste),
        "son_guncelleme_zamani_utc": datetime.now(timezone.utc).isoformat(),
        "taranan_ana_urller": birlesik_urller,
        "dosyalar": tum_liste,
    }
    _save_json_atomic(katalog_yolu, guncel_katalog)
    return katalog_yolu, len(tum_liste)


def tek_pdf_indir_ve_kaydet(
    pdf_kayit: Dict[str, Any],
    cikti_klasoru: str,
    hata_kaydedici: HataKaydedici,
    headers: Dict[str, str],
    sira_bilgisi: str = ""
) -> Optional[Dict[str, Any]]:
    pdf_url = pdf_kayit["pdf_indirme_url"]
    orijinal_dosya_adi, filename = pdf_dosya_adlarini_hesapla(pdf_kayit)

    dosya_yolu = os.path.join(cikti_klasoru, filename)
    gecici_dosya_yolu = f"{dosya_yolu}.part"
    metadata_dosya_adi = f"{filename}.metadata.json"
    metadata_dosya_yolu = os.path.join(cikti_klasoru, metadata_dosya_adi)

    detay_html_icerik = pdf_kayit.get("_detay_raw_html")
    kaydedilen_html_dosyasi = kaynak_html_diske_yaz(cikti_klasoru, filename, detay_html_icerik)
    if not kaydedilen_html_dosyasi and pdf_kayit.get("detay_sayfasi_ham_html_dosyasi"):
        aday_html_yol = os.path.join(cikti_klasoru, pdf_kayit["detay_sayfasi_ham_html_dosyasi"])
        if os.path.exists(aday_html_yol):
            kaydedilen_html_dosyasi = pdf_kayit["detay_sayfasi_ham_html_dosyasi"]
    if not kaydedilen_html_dosyasi and pdf_kayit.get("rapor_detay_sayfasi_url"):
        indirilen_html = sunucu_ham_html_indir(pdf_kayit["rapor_detay_sayfasi_url"], headers=headers)
        if indirilen_html:
            kaydedilen_html_dosyasi = kaynak_html_diske_yaz(cikti_klasoru, filename, indirilen_html)

    goreli_dosya_yolu = os.path.relpath(dosya_yolu, cikti_klasoru).replace("\\", "/")

    if os.path.exists(dosya_yolu) and os.path.exists(metadata_dosya_yolu):
        try:
            with open(dosya_yolu, "rb") as pf:
                ilk_baytlar = pf.read(1024)
            if b"%PDF-" in ilk_baytlar:
                with open(metadata_dosya_yolu, "r", encoding="utf-8") as mf:
                    mevcut_meta = json.load(mf)
                hata_kaydedici.indirme_hatasi_sil(pdf_url)
                print(f"  {sira_bilgisi} Zaten mevcut ve geçerli PDF, atlanıyor: {filename}")
                return mevcut_meta
        except Exception:
            pass

    max_deneme = 3
    son_hata_mesaji = ""
    son_http_kodu: Optional[int] = None
    kalici_mi = False

    for deneme in range(1, max_deneme + 1):
        print(f"  {sira_bilgisi} İndiriliyor: {filename} (Deneme {deneme}/{max_deneme})")
        try:
            if os.path.exists(gecici_dosya_yolu):
                try:
                    os.remove(gecici_dosya_yolu)
                except Exception:
                    pass

            pdf_req = urllib.request.Request(pdf_url, headers=headers)
            sha256_hash = hashlib.sha256()
            toplam_boyut = 0
            ilk_parca = b""

            with urllib.request.urlopen(pdf_req, timeout=60) as response:
                son_http_kodu = getattr(response, "status", None) or response.getcode()
                http_headers = dict(response.info())
                content_type = http_headers.get("Content-Type") or http_headers.get("content-type")
                last_modified = http_headers.get("Last-Modified") or http_headers.get("last-modified")
                content_disposition = http_headers.get("Content-Disposition") or http_headers.get("content-disposition")

                with open(gecici_dosya_yolu, "wb") as f:
                    while True:
                        chunk = response.read(1024 * 64)
                        if not chunk:
                            break
                        if len(ilk_parca) < 1024:
                            ilk_parca += chunk[: 1024 - len(ilk_parca)]
                        f.write(chunk)
                        sha256_hash.update(chunk)
                        toplam_boyut += len(chunk)

            if b"%PDF-" not in ilk_parca:
                try:
                    os.remove(gecici_dosya_yolu)
                except Exception:
                    pass
                onizleme = ilk_parca[:200].decode("utf-8", errors="replace")
                raise ValueError(
                    f"İndirilen içerik geçerli bir PDF değil (%PDF- imzası bulunamadı, Content-Type: {content_type}). "
                    f"İlk baytlar: {onizleme!r}"
                )

            os.replace(gecici_dosya_yolu, dosya_yolu)

            temiz_kayit = {k: v for k, v in pdf_kayit.items() if k != "_detay_raw_html"}

            tam_metadata = {
                "dosya_adi": filename,
                "orijinal_dosya_adi": orijinal_dosya_adi,
                "dosya_yolu": goreli_dosya_yolu,
                "detay_sayfasi_ham_html_dosyasi": kaydedilen_html_dosyasi,
                "mime_type": content_type,
                "http_status_code": son_http_kodu,
                "http_response_headers": http_headers,
                "dosya_boyutu_byte": toplam_boyut,
                "sha256": sha256_hash.hexdigest(),
                "sunucu_son_degisiklik_tarihi": last_modified,
                "content_disposition": content_disposition,
                "indirme_zamani_utc": datetime.now(timezone.utc).isoformat(),
                "nereden_geldi": {
                    "kurum_domain": temiz_kayit.get("kaynak_domain"),
                    "ana_giris_url": temiz_kayit.get("ana_giris_url"),
                    "kategori_url": temiz_kayit.get("kategori_url"),
                    "kategori_adi": temiz_kayit.get("kategori_adi"),
                    "bulundugu_liste_sayfasi_url": temiz_kayit.get("bulundugu_liste_sayfasi_url"),
                    "bulundugu_sayfa_no": temiz_kayit.get("bulundugu_sayfa_no"),
                    "rapor_detay_sayfasi_url": temiz_kayit.get("rapor_detay_sayfasi_url"),
                    "pdf_indirme_url": pdf_url,
                },
                "sayfa_ham_verisi": {
                    **(temiz_kayit.get("belge_bilgisi") or {}),
                    "liste_link_metni": temiz_kayit.get("liste_link_metni"),
                    "liste_link_title_attr": temiz_kayit.get("liste_link_title_attr"),
                    "indirme_link_metni": temiz_kayit.get("indirme_link_metni"),
                    "indirme_link_title_attr": temiz_kayit.get("indirme_link_title_attr"),
                },
            }

            _save_json_atomic(metadata_dosya_yolu, tam_metadata)
            hata_kaydedici.indirme_hatasi_sil(pdf_url)
            print(f"    -> Kaydedildi: {filename} (+ {metadata_dosya_adi})")
            return tam_metadata

        except urllib.error.HTTPError as he:
            son_http_kodu = he.code
            son_hata_mesaji = f"HTTPError {he.code}: {he.reason}"
            if os.path.exists(gecici_dosya_yolu):
                try:
                    os.remove(gecici_dosya_yolu)
                except Exception:
                    pass
            print(f"    -> HTTP Hatası ({pdf_url}): {son_hata_mesaji}")
            if he.code == 404:
                kalici_mi = True
                break
            if deneme < max_deneme:
                time.sleep(3 * deneme)
        except Exception as e:
            son_hata_mesaji = f"{type(e).__name__}: {e}"
            if os.path.exists(gecici_dosya_yolu):
                try:
                    os.remove(gecici_dosya_yolu)
                except Exception:
                    pass
            print(f"    -> Hata oluştu ({pdf_url}): {son_hata_mesaji}")
            if deneme < max_deneme:
                time.sleep(3 * deneme)

    temiz_kayit = {k: v for k, v in pdf_kayit.items() if k != "_detay_raw_html"}
    if kaydedilen_html_dosyasi:
        temiz_kayit["detay_sayfasi_ham_html_dosyasi"] = kaydedilen_html_dosyasi
    print(f"    -> [HATA KAYDI] {filename} ({pdf_url}) indirilemedi, hata.json'a kaydediliyor.")
    hata_kaydedici.indirme_hatasi_ekle(
        pdf_url=pdf_url,
        hata_mesaji=son_hata_mesaji or "Bilinmeyen indirme hatası",
        http_kodu=son_http_kodu,
        pdf_kayit=temiz_kayit,
        kalici_hata=kalici_mi
    )
    return None


def raporlari_tara_ve_indir(
    url_listesi: List[str],
    toplam_sayfa: Optional[int],
    cikti_klasoru: str,
    kategori_kalibi: str = "/reports/category/",
    detay_kalibi: str = "/reports/",
    derinlik: int = 0
):
    if not os.path.exists(cikti_klasoru):
        os.makedirs(cikti_klasoru, exist_ok=True)
        print(f"[*] Çıktı klasörü oluşturuldu: {cikti_klasoru}")

    hata_kaydedici = HataKaydedici(cikti_klasoru)
    tum_metadatalar: List[Dict[str, Any]] = []
    headers = dict(VARSAYILAN_HEADERS)

    driver = None
    if SELENIUM_AVAILABLE and Options is not None and webdriver is not None:
        try:
            chrome_options = Options()
            chrome_options.add_argument("--headless=new")
            chrome_options.add_argument("--disable-gpu")
            chrome_options.add_argument("--no-sandbox")
            chrome_options.add_argument(f"User-Agent={headers['User-Agent']}")
            driver = webdriver.Chrome(options=chrome_options)
        except Exception as de:
            print(f"[!] Headless Chrome başlatılamadı ({de}), doğrudan HTTP/HTML ayrıştırıcı ile devam edilecek.")
    else:
        print("[!] Selenium kurulu değil, doğrudan HTTP/HTML ayrıştırıcı ile devam edilecek.")

    taranacak_kategoriler: Dict[str, Dict[str, Any]] = {}

    try:
        for ana_url in url_listesi:
            if not ana_url.startswith("http://") and not ana_url.startswith("https://"):
                ana_url = "https://" + ana_url

            print(f"\n[*] Ana sayfa/kategori inceleniyor: {ana_url}")
            try:
                ana_meta, ana_raw_html, links = sayfa_yukle_ve_ayristir(driver, ana_url, headers=headers, bekleme_sn=4.0)
            except Exception as e:
                err_msg = f"{type(e).__name__}: {e}"
                print(f"  [-] Ana kategori açılamadı ({ana_url}): {err_msg}")
                hata_kaydedici.kategori_hatasi_ekle(
                    ana_url,
                    1,
                    err_msg,
                    sonraki_sayfalari_tara=True,
                    toplam_sayfa=toplam_sayfa
                )
                continue

            ana_baslik = ana_meta.get("document_title") or slug_baslik_coz(ana_url)
            taranacak_kategoriler[ana_url] = {
                "ana_kaynak_url": ana_url,
                "kategori_url": ana_url,
                "kategori_adi": slug_baslik_coz(ana_url) or ana_baslik,
            }

            for link in links:
                try:
                    href = link.get_attribute("href")
                    if href and kategori_kalibi and kategori_kalibi in href:
                        alt_kategori_url = urllib.parse.urljoin(ana_url, href)
                        link_metni = link.text or slug_baslik_coz(alt_kategori_url)
                        if alt_kategori_url not in taranacak_kategoriler:
                            taranacak_kategoriler[alt_kategori_url] = {
                                "ana_kaynak_url": ana_url,
                                "kategori_url": alt_kategori_url,
                                "kategori_adi": link_metni,
                            }
                except Exception:
                    pass

        print(
            f"\n[*] Toplam {len(taranacak_kategoriler)} adet kategori (ana + alt) "
            "belirlendi. Sayfalar taranıyor..."
        )

        rapor_kayitlari: Dict[str, Dict[str, Any]] = {}
        dogrudan_pdf_kayitlari: List[Dict[str, Any]] = []
        gorulen_pdf_urls = set()

        for kat_url, kat_bilgi in taranacak_kategoriler.items():
            sayfa = 1
            kategori_gorulen_urls = set()
            ardisik_sayfa_hatasi = 0

            while True:
                if toplam_sayfa is not None and toplam_sayfa > 0 and sayfa > toplam_sayfa:
                    break

                parsed_url = urllib.parse.urlparse(kat_url)
                query_params = urllib.parse.parse_qs(parsed_url.query)
                if sayfa > 1 or "page" in query_params:
                    query_params["page"] = [str(sayfa)]

                new_query = urllib.parse.urlencode(query_params, doseq=True)
                current_url = urllib.parse.urlunparse((
                    parsed_url.scheme,
                    parsed_url.netloc,
                    parsed_url.path,
                    parsed_url.params,
                    new_query,
                    parsed_url.fragment,
                ))

                try:
                    sayfa_meta, sayfa_raw_html, links = sayfa_yukle_ve_ayristir(
                        driver, current_url, headers=headers, bekleme_sn=3.0
                    )
                    bulunan_yeni = 0
                    kategori_ici_yeni = 0

                    for link in links:
                        try:
                            href = link.get_attribute("href")
                        except Exception:
                            continue
                        if not href:
                            continue

                        tam_url = urllib.parse.urljoin(current_url, href)

                        if pdf_baglantisi_mi(link, tam_url, detay_kalibi=detay_kalibi):
                            if tam_url not in kategori_gorulen_urls:
                                kategori_gorulen_urls.add(tam_url)
                                kategori_ici_yeni += 1
                            if tam_url not in gorulen_pdf_urls:
                                gorulen_pdf_urls.add(tam_url)
                                yeni_kayit = {
                                    "kaynak_domain": parsed_url.netloc,
                                    "ana_giris_url": kat_bilgi["ana_kaynak_url"],
                                    "kategori_url": kat_url,
                                    "kategori_adi": kat_bilgi["kategori_adi"] or slug_baslik_coz(kat_url),
                                    "bulundugu_liste_sayfasi_url": current_url,
                                    "bulundugu_sayfa_no": sayfa,
                                    "rapor_detay_sayfasi_url": current_url,
                                    "liste_link_metni": link.text,
                                    "liste_link_title_attr": link.get_attribute("title"),
                                    "pdf_indirme_url": tam_url,
                                    "indirme_link_metni": link.text,
                                    "indirme_link_title_attr": link.get_attribute("title"),
                                    "belge_bilgisi": sayfa_meta,
                                    "_detay_raw_html": sayfa_raw_html,
                                }
                                _, hedef_fname = pdf_dosya_adlarini_hesapla(yeni_kayit)
                                kaydedilen_html = kaynak_html_diske_yaz(cikti_klasoru, hedef_fname, sayfa_raw_html)
                                if kaydedilen_html:
                                    yeni_kayit["detay_sayfasi_ham_html_dosyasi"] = kaydedilen_html
                                dogrudan_pdf_kayitlari.append(yeni_kayit)
                                bulunan_yeni += 1
                            continue

                        if detay_kalibi and detay_kalibi in href:
                            if kategori_kalibi and kategori_kalibi in href:
                                continue
                            if tam_url not in kategori_gorulen_urls:
                                kategori_gorulen_urls.add(tam_url)
                                kategori_ici_yeni += 1
                            if tam_url not in rapor_kayitlari:
                                rapor_kayitlari[tam_url] = {
                                    "kaynak_domain": parsed_url.netloc,
                                    "ana_giris_url": kat_bilgi["ana_kaynak_url"],
                                    "kategori_url": kat_url,
                                    "kategori_adi": kat_bilgi["kategori_adi"] or slug_baslik_coz(kat_url),
                                    "bulundugu_liste_sayfasi_url": current_url,
                                    "bulundugu_sayfa_no": sayfa,
                                    "rapor_detay_sayfasi_url": tam_url,
                                    "liste_link_metni": link.text,
                                    "liste_link_title_attr": link.get_attribute("title"),
                                }
                                bulunan_yeni += 1

                    ardisik_sayfa_hatasi = 0
                    hata_kaydedici.kategori_hatasi_sil(kat_url, sayfa)

                    if kategori_ici_yeni > 0:
                        print(
                            f"  [+] [Sayfa {sayfa}] {kat_url} -> "
                            f"{bulunan_yeni} yeni kayıt ({kategori_ici_yeni} kategori içi bağlantı) bulundu."
                        )
                        sayfa += 1
                    else:
                        if sayfa == 1:
                            err_msg = f"Kategori sayfasının ilk sayfasında hiç içerik bağlantısı bulunamadı: {current_url}"
                            print(f"  [HATA] {err_msg}")
                            hata_kaydedici.kategori_hatasi_ekle(
                                kat_url,
                                sayfa,
                                err_msg,
                                kat_bilgi=kat_bilgi,
                                sonraki_sayfalari_tara=True,
                                toplam_sayfa=toplam_sayfa
                            )
                        break
                except Exception as e:
                    err_msg = f"{type(e).__name__}: {e}"
                    ardisik_sayfa_hatasi += 1
                    sonraki_sayfa_var = (toplam_sayfa is None) or (sayfa < toplam_sayfa)
                    if ardisik_sayfa_hatasi < 3 and sonraki_sayfa_var:
                        print(
                            f"  [-] Kategori sayfası taranamadı ({current_url}): {err_msg} -> "
                            f"hata.json'a kaydedildi, sayfa {sayfa + 1} ile devam ediliyor."
                        )
                        hata_kaydedici.kategori_hatasi_ekle(
                            kat_url,
                            sayfa,
                            err_msg,
                            kat_bilgi=kat_bilgi,
                            sonraki_sayfalari_tara=False,
                            toplam_sayfa=toplam_sayfa
                        )
                        sayfa += 1
                        continue
                    else:
                        print(
                            f"  [-] Kategori sayfası ardışık hata nedeniyle durduruldu ({current_url}): {err_msg} -> "
                            f"Kalan sayfalar retry ile taranmak üzere hata.json'a kaydedildi."
                        )
                        hata_kaydedici.kategori_hatasi_ekle(
                            kat_url,
                            sayfa,
                            err_msg,
                            kat_bilgi=kat_bilgi,
                            sonraki_sayfalari_tara=True,
                            toplam_sayfa=toplam_sayfa
                        )
                        break

        print(
            f"\n[*] Toplam {len(rapor_kayitlari)} adet rapor detay sayfası ve "
            f"{len(dogrudan_pdf_kayitlari)} adet doğrudan PDF bağlantısı bulundu."
        )

        gercek_pdf_kayitlari: List[Dict[str, Any]] = list(dogrudan_pdf_kayitlari)

        for i, (rapor_url, kaynak_meta) in enumerate(rapor_kayitlari.items()):
            print(f"  [{i+1}/{len(rapor_kayitlari)}] Detay sayfası inceleniyor: {rapor_url}")
            try:
                sayfa_meta, raw_html, detay_links = sayfa_yukle_ve_ayristir(
                    driver, rapor_url, headers=headers, bekleme_sn=2.0
                )
                bulunan_pdf_sayisi = 0

                for d_link in detay_links:
                    try:
                        d_href = d_link.get_attribute("href")
                    except Exception:
                        continue
                    if not d_href:
                        continue

                    pdf_url = urllib.parse.urljoin(rapor_url, d_href)
                    if pdf_baglantisi_mi(d_link, pdf_url, detay_kalibi=detay_kalibi):
                        if pdf_url not in gorulen_pdf_urls:
                            gorulen_pdf_urls.add(pdf_url)
                            kayit = {
                                **kaynak_meta,
                                "pdf_indirme_url": pdf_url,
                                "indirme_link_metni": d_link.text,
                                "indirme_link_title_attr": d_link.get_attribute("title"),
                                "belge_bilgisi": sayfa_meta,
                                "_detay_raw_html": raw_html,
                            }
                            _, hedef_fname = pdf_dosya_adlarini_hesapla(kayit)
                            kaydedilen_html = kaynak_html_diske_yaz(cikti_klasoru, hedef_fname, raw_html)
                            if kaydedilen_html:
                                kayit["detay_sayfasi_ham_html_dosyasi"] = kaydedilen_html
                            gercek_pdf_kayitlari.append(kayit)
                            bulunan_pdf_sayisi += 1

                hata_kaydedici.detay_hatasi_sil(rapor_url)
                if bulunan_pdf_sayisi == 0:
                    uyari_msg = "Detay sayfasında geçerli bir PDF bağlantısı bulunamadı."
                    print(f"    [!] {uyari_msg} ({rapor_url})")
                    hata_kaydedici.detay_hatasi_ekle(rapor_url, uyari_msg, kaynak_meta=kaynak_meta)
            except Exception as e:
                err_msg = f"{type(e).__name__}: {e}"
                print(f"  [-] Detay sayfası okunamadı ({rapor_url}): {err_msg}")
                hata_kaydedici.detay_hatasi_ekle(rapor_url, err_msg, kaynak_meta=kaynak_meta)

        if derinlik and derinlik > 0:
            print(f"\n[*] Derinlikli tarama başlatılıyor (maksimum derinlik: {derinlik}, aynı domain)...")
            izinli_domainler = {urllib.parse.urlparse(u).netloc for u in url_listesi if u}
            ziyaret_edilen_sayfalar = set()
            bfs_kuyruk = deque((u, 0) for u in url_listesi if u)
            while bfs_kuyruk:
                sayfa_url, seviye = bfs_kuyruk.popleft()
                norm_url = sayfa_url.split("#")[0]
                if norm_url in ziyaret_edilen_sayfalar:
                    continue
                ziyaret_edilen_sayfalar.add(norm_url)
                try:
                    sayfa_meta, raw_html, sayfa_links = sayfa_ac_ve_oku(
                        driver, norm_url, headers=headers, bekleme_sn=1.0
                    )
                except Exception as e:
                    print(f"  [-] Derinlikli tarama sayfası okunamadı (seviye {seviye}, {norm_url}): {type(e).__name__}: {e}")
                    continue

                parsed_cur = urllib.parse.urlparse(norm_url)
                for lnk in sayfa_links:
                    try:
                        href = lnk.get_attribute("href")
                    except Exception:
                        continue
                    if not href:
                        continue
                    hedef = urllib.parse.urljoin(norm_url, href).split("#")[0]
                    parsed_hedef = urllib.parse.urlparse(hedef)
                    if parsed_hedef.scheme not in ("http", "https"):
                        continue
                    if pdf_baglantisi_mi(lnk, hedef, detay_kalibi=detay_kalibi):
                        if hedef not in gorulen_pdf_urls:
                            gorulen_pdf_urls.add(hedef)
                            kayit = {
                                "kaynak_domain": parsed_cur.netloc,
                                "ana_giris_url": norm_url,
                                "kategori_url": norm_url,
                                "kategori_adi": slug_baslik_coz(norm_url),
                                "bulundugu_liste_sayfasi_url": norm_url,
                                "bulundugu_sayfa_no": 1,
                                "rapor_detay_sayfasi_url": norm_url,
                                "pdf_indirme_url": hedef,
                                "indirme_link_metni": lnk.text,
                                "indirme_link_title_attr": lnk.get_attribute("title"),
                                "belge_bilgisi": sayfa_meta,
                                "_detay_raw_html": raw_html,
                            }
                            _, hedef_fname = pdf_dosya_adlarini_hesapla(kayit)
                            kaydedilen_html = kaynak_html_diske_yaz(cikti_klasoru, hedef_fname, raw_html)
                            if kaydedilen_html:
                                kayit["detay_sayfasi_ham_html_dosyasi"] = kaydedilen_html
                            gercek_pdf_kayitlari.append(kayit)
                    elif seviye < derinlik and parsed_hedef.netloc in izinli_domainler and hedef not in ziyaret_edilen_sayfalar:
                        bfs_kuyruk.append((hedef, seviye + 1))

        print(f"\n[*] Toplam {len(gercek_pdf_kayitlari)} adet PDF bağlantısı tespit edildi.")
        print("[*] İndirme işlemi başlatılıyor...\n")

        izleyici = IlerlemeIzleyici("BelgeIndirici", cikti_klasoru, toplam=len(gercek_pdf_kayitlari))
        for i, pdf_kayit in enumerate(gercek_pdf_kayitlari):
            sira_str = f"[{i+1}/{len(gercek_pdf_kayitlari)}]"
            meta = tek_pdf_indir_ve_kaydet(
                pdf_kayit=pdf_kayit,
                cikti_klasoru=cikti_klasoru,
                hata_kaydedici=hata_kaydedici,
                headers=headers,
                sira_bilgisi=sira_str
            )
            if meta:
                tum_metadatalar.append(meta)
            izleyici.kaydet(
                islenen=i + 1,
                indirilen=len(tum_metadatalar),
                son_islenen=pdf_kayit.get("pdf_indirme_url", ""),
                toplam=len(gercek_pdf_kayitlari),
                ek_alanlar={"hata_dosyasi": "hata.json"},
            )
            print(f"    [İLERLEME] {izleyici.ozet_metni()}")

    except Exception as e:
        err_msg = f"{type(e).__name__}: {e}"
        tb_str = traceback.format_exc()
        print(f"[HATA] Kritik bir hata meydana geldi: {err_msg}")
        hata_kaydedici.kritik_hata_ekle(err_msg, tb_str)
    finally:
        try:
            driver.quit()
        except Exception:
            pass
        katalog_yolu, toplam_katalog = katalog_guncelle(cikti_klasoru, tum_metadatalar, url_listesi)
        print(
            f"\n[BİLGİ] İşlem sona erdi. Bu çalışmada işlenen: {len(tum_metadatalar)} | "
            f"Katalogdaki toplam dosya: {toplam_katalog}"
        )
        print(f"[BİLGİ] Toplu metadata kataloğu: {katalog_yolu}")
        if os.path.exists(hata_kaydedici.hata_dosyasi):
            print(f"[BİLGİ] Hata kayıtları: {hata_kaydedici.hata_dosyasi}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Sayıştay ve diğer kamu sitelerinden PDF rapor, ham HTML ve metadata indirme aracı.",
        formatter_class=argparse.RawTextHelpFormatter,
        epilog=(
            "Örnek kullanım:\n"
            "  python dosya_indirici.py -u https://www.sayistay.gov.tr/reports/category/13-faaliyet-genel-degerlendirme-raporlari -o faaliyetler\n"
            "  python dosya_indirici.py -u url1 url2 -s 5 -o indirilen_raporlar\n"
        ),
    )

    parser.add_argument(
        "-u",
        "--urls",
        nargs="+",
        required=True,
        help="Taranacak sayfa veya kategori adresleri"
    )
    parser.add_argument(
        "-s",
        "--sayfa",
        type=int,
        default=None,
        help="Her kategori için taranacak maksimum sayfa sayısı (varsayılan: sınırsız / tüm sayfalar)"
    )
    parser.add_argument(
        "-o",
        "--cikti",
        default="indirilen_pdfler",
        help="PDF, ham HTML ve metadata dosyalarının kaydedileceği klasör adı"
    )
    parser.add_argument(
        "--category-pattern",
        default="/reports/category/",
        help="Alt kategori linklerini tespit etmek için URL alt dizgesi (varsayılan: /reports/category/)"
    )
    parser.add_argument(
        "--detail-pattern",
        default="/reports/",
        help="Rapor detay sayfalarını tespit etmek için URL alt dizgesi (varsayılan: /reports/)"
    )
    parser.add_argument(
        "-d",
        "--depth",
        type=int,
        default=0,
        help="Aynı domain içinde alt linklere inilecek maksimum derinlik (varsayılan: 0 = sadece kategori/detay modu)"
    )

    args = parser.parse_args()
    log_dosyasi_bagla("belge_indirici.log", use_logging=False, tee_stdio=True)
    raporlari_tara_ve_indir(
        url_listesi=args.urls,
        toplam_sayfa=args.sayfa,
        cikti_klasoru=args.cikti,
        kategori_kalibi=args.category_pattern,
        detay_kalibi=args.detail_pattern,
        derinlik=args.depth
    )
