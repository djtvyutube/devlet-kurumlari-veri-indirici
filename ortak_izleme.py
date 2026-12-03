import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta
from typing import Any, Dict, Optional


REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
LOGS_DIR = os.path.join(REPO_ROOT, "logs")


class _TeeStream:
    def __init__(self, orig_stream, log_file):
        self._orig = orig_stream
        self._log_file = log_file

    def write(self, data):
        self._orig.write(data)
        try:
            self._log_file.write(data)
            self._log_file.flush()
        except Exception:
            pass
        return len(data)

    def flush(self):
        self._orig.flush()
        try:
            self._log_file.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._orig, name)


def log_dosyasi_bagla(dosya_adi: str, use_logging: bool = True, tee_stdio: bool = False) -> str:
    os.makedirs(LOGS_DIR, exist_ok=True)
    log_yolu = os.path.join(LOGS_DIR, dosya_adi)

    if use_logging:
        root_logger = logging.getLogger()
        abs_target = os.path.abspath(log_yolu)
        zaten_var = any(
            isinstance(h, logging.FileHandler) and os.path.abspath(getattr(h, "baseFilename", "")) == abs_target
            for h in root_logger.handlers
        )
        if not zaten_var:
            fh = logging.FileHandler(log_yolu, encoding="utf-8")
            fh.setLevel(logging.INFO)
            fh.setFormatter(
                logging.Formatter("[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s", datefmt="%H:%M:%S")
            )
            root_logger.addHandler(fh)

    if tee_stdio and not isinstance(sys.stdout, _TeeStream):
        lf = open(log_yolu, "a", encoding="utf-8", buffering=1)
        sys.stdout = _TeeStream(sys.stdout, lf)
        sys.stderr = _TeeStream(sys.stderr, lf)

    return log_yolu


def sure_bicimle(saniye: Optional[float]) -> str:
    if saniye is None or saniye < 0:
        return "hesaplanıyor"
    s = int(saniye)
    gun, s = divmod(s, 86400)
    saat, s = divmod(s, 3600)
    dakika, s = divmod(s, 60)
    if gun > 0:
        return f"{gun}g {saat}sa {dakika}dk"
    if saat > 0:
        return f"{saat}sa {dakika}dk {s}sn"
    if dakika > 0:
        return f"{dakika}dk {s}sn"
    return f"{s}sn"


class IlerlemeIzleyici:
    def __init__(self, modul: str, hedef_klasor: str, toplam: int = 0, dosya_adi: str = "ilerleme_durumu.json"):
        self.modul = modul
        self.hedef_klasor = hedef_klasor
        self.dosya_yolu = os.path.join(hedef_klasor, dosya_adi)
        self.toplam = max(0, int(toplam or 0))
        self.baslangic_ts = time.time()
        self.son_durum: Dict[str, Any] = {}

    def hesapla(
        self,
        islenen: int,
        indirilen: int,
        son_islenen: str = "",
        toplam: Optional[int] = None,
        ek_alanlar: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if toplam is not None:
            self.toplam = max(0, int(toplam))

        gecen_sn = max(0.001, time.time() - self.baslangic_ts)
        hiz_dosya_sn = round(indirilen / gecen_sn, 3)
        islem_hizi_sn = islenen / gecen_sn if islenen > 0 else 0.0

        yuzde = round((islenen / self.toplam) * 100.0, 2) if self.toplam > 0 else 0.0
        if yuzde > 100.0:
            yuzde = 100.0

        kalan_sn: Optional[float] = None
        tahmini_bitis: Optional[str] = None
        if self.toplam > 0 and islenen > 0 and islenen < self.toplam and islem_hizi_sn > 0:
            kalan_sn = round((self.toplam - islenen) / islem_hizi_sn, 1)
            tahmini_bitis = (datetime.now() + timedelta(seconds=kalan_sn)).strftime("%Y-%m-%d %H:%M:%S")
        elif self.toplam > 0 and islenen >= self.toplam:
            kalan_sn = 0.0
            tahmini_bitis = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        durum: Dict[str, Any] = {
            "modul": self.modul,
            "islenen": islenen,
            "toplam": self.toplam,
            "yuzde": yuzde,
            "indirilen": indirilen,
            "hiz_dosya_sn": hiz_dosya_sn,
            "gecen_sure_sn": round(gecen_sn, 1),
            "tahmini_kalan_sn": kalan_sn,
            "tahmini_bitis": tahmini_bitis,
            "son_islenen": son_islenen,
            "guncelleme_zamani": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        if ek_alanlar:
            durum.update(ek_alanlar)
        self.son_durum = durum
        return durum

    def kaydet(
        self,
        islenen: int,
        indirilen: int,
        son_islenen: str = "",
        toplam: Optional[int] = None,
        ek_alanlar: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        durum = self.hesapla(islenen, indirilen, son_islenen=son_islenen, toplam=toplam, ek_alanlar=ek_alanlar)
        try:
            os.makedirs(self.hedef_klasor, exist_ok=True)
            tmp = f"{self.dosya_yolu}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(durum, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.dosya_yolu)
        except Exception:
            pass
        return durum

    def ozet_metni(self) -> str:
        d = self.son_durum
        if not d:
            return ""
        kalan_str = sure_bicimle(d.get("tahmini_kalan_sn"))
        bitis_str = d.get("tahmini_bitis") or "-"
        return (
            f"%{d['yuzde']:.2f} ({d['islenen']}/{d['toplam']}) | "
            f"Hız: {d['hiz_dosya_sn']:.2f} dosya/sn | "
            f"Tahmini Bitiş: {bitis_str} (Kalan: {kalan_str})"
        )
