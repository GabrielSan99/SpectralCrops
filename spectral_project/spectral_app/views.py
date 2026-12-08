from functools import wraps

from django.shortcuts import render, redirect
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.views.decorators.csrf import csrf_exempt
from django.http import (StreamingHttpResponse, JsonResponse, FileResponse, HttpResponse, Http404,
                         HttpResponseNotModified)
from django.utils.http import http_date
from django.views.static import was_modified_since
from django.core.files.base import ContentFile
from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

import pigpio
from .camera_functions import ArducamCamera
from .models import (FilterPosition, BandParameter, GeometricCalibration,
                     ReflectanceCalibration, ReflectanceZeroCalibration,
                     DataAcquisition, ROIMeasurement, Project, Annotation, CameraSettings,
                     DEFAULT_FILTER_NAME, RoutineStep, ROUTINE_LED_ALL)
import os
import shutil
import tempfile
import zipfile
import csv
import io
from pathlib import Path
from datetime import datetime
import base64
import json
import re
import threading
import uuid
import time
import cv2
import numpy as np


# ─────────────────────────────────────────────────────────────
# Projeto ativo (sessao do navegador) -- Data Acquisition, Parametrizacao e
# Analysis só ficam acessíveis com um projeto selecionado na Home; as
# calibracoes e aquisicoes feitas a partir dai ficam vinculadas a ele.
# ─────────────────────────────────────────────────────────────
def _visible_projects(request):
    """Projetos que o usuario logado pode ver/selecionar: so os proprios --
    exceto superusuario (Admin), que enxerga os de todo mundo, mesmo
    privilegio de quem usa o Django admin. Base de todo o isolamento por
    usuario: qualquer coisa que busque Project (ou algo ligado a um) deve
    passar por aqui em vez de Project.objects.all()/filter direto."""
    if request.user.is_superuser:
        return Project.objects.select_related('owner').all()
    return Project.objects.select_related('owner').filter(owner=request.user)


def _get_active_project(request):
    pid = request.session.get('active_project_id')
    if not pid:
        return None
    return _visible_projects(request).filter(id=pid).first()


def _owned_acquisition(request, acq_id):
    """DataAcquisition pelo id, so se o projeto dela for visivel pro usuario
    logado (ver _visible_projects) -- None se nao existe OU pertence a outro
    usuario. Fecha o buraco de IDOR de endpoints que recebem acq_id vindo
    direto do cliente (annotation_save, auto_classify, etc)."""
    return DataAcquisition.objects.filter(id=acq_id, project__in=_visible_projects(request)).first()


def require_project(view_func):
    """Gate de pagina: sem projeto ativo, manda pra Home com um aviso."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not _get_active_project(request):
            messages.warning(request, "Selecione um projeto na Home antes de continuar.")
            return redirect('index')
        return view_func(request, *args, **kwargs)
    return wrapper


def _band_camera_last_changed(project):
    """Timestamp da ultima mudanca em CameraSettings ou em QUALQUER
    BandParameter (intensidade/exposicao) desse projeto -- None se nao
    existir nenhum dos dois ainda. Usado pra saber se uma calibracao de
    reflectancia ficou desatualizada (ver _reflectance_stale): ela so vale
    pras condicoes de captura (camera + LED) do momento em que foi feita."""
    ts = None
    cs = CameraSettings.objects.filter(project=project).first()
    if cs:
        ts = cs.updated
    band_ts = BandParameter.objects.filter(project=project).aggregate(m=Max('updated'))['m']
    if band_ts and (ts is None or band_ts > ts):
        ts = band_ts
    return ts


def _reflectance_stale(project):
    """(refl_stale, refl0_stale): True quando a calibracao de reflectancia
    100%/0% (respectivamente) EXISTE mas e mais antiga que a ultima mudanca
    de camera/iluminacao -- ou seja, foi feita sob condicoes que ja nao
    valem mais e precisa ser refeita antes de confiar nos dados. Quando a
    calibracao nem existe ainda, isso e "faltando" (ver _missing_calibrations),
    nao "desatualizada" -- aqui sempre False nesse caso."""
    changed = _band_camera_last_changed(project)
    if not changed:
        return False, False
    refl = ReflectanceCalibration.objects.filter(project=project).first()
    refl0 = ReflectanceZeroCalibration.objects.filter(project=project).first()
    refl_stale = bool(refl and refl.created < changed)
    refl0_stale = bool(refl0 and refl0.created < changed)
    return refl_stale, refl0_stale


def _calibration_status(project):
    """Status das 3 calibracoes desse projeto (espacial, reflectancia 100% e
    0%), cada uma em um de 3 estados -- "missing" (nunca feita), "stale"
    (feita, mas camera/LED mudaram depois -- so se aplica as 2 de
    reflectancia, ver _reflectance_stale) ou "ok". Usado tanto pro gate de
    Data Acquisition (_missing_calibrations) quanto pros chips de status na
    Home (ver views.index)."""
    geo_ok = GeometricCalibration.objects.filter(project=project).exists()
    refl_exists = ReflectanceCalibration.objects.filter(project=project).exists()
    refl0_exists = ReflectanceZeroCalibration.objects.filter(project=project).exists()
    refl_stale, refl0_stale = _reflectance_stale(project) if (refl_exists or refl0_exists) else (False, False)

    def _status(exists, stale):
        if not exists:
            return "missing"
        return "stale" if stale else "ok"

    return {"geo": "ok" if geo_ok else "missing",
            "refl": _status(refl_exists, refl_stale),
            "refl0": _status(refl0_exists, refl0_stale)}


def _missing_calibrations(project, status=None):
    """Lista (em PT) o que falta calibrar (ou recalibrar) nesse projeto pra
    Data Acquisition fazer sentido -- sem isso, a captura nao tem % de
    reflectancia pra basear nada. Reflectancia desatualizada (parametros de
    camera/LED mudaram depois da calibracao, ver _reflectance_stale) conta
    como faltando tambem -- os dados novos nao seriam comparaveis aos da
    calibracao antiga. `status` opcional evita recalcular _calibration_status
    quando o chamador ja tiver ele em maos (ver views.index).

    A calibracao ESPACIAL (mm/px) NAO entra aqui de proposito -- ainda nao e
    usada em nenhuma conta de verdade (ROIMeasurement guarda tudo em pixels,
    nao em mm), so fica disponivel pra quando isso for implementado. Pode ser
    feita a qualquer momento, inclusive depois de ja existirem aquisicoes --
    ela nao "revela" nada sobre fotos passadas, so passa a valer daqui pra
    frente pra converter pixel -> mm nas medidas (ver GeometricCalibration)."""
    status = status or _calibration_status(project)
    missing = []
    if status["refl"] == "missing":
        missing.append("reflectância 100%")
    elif status["refl"] == "stale":
        missing.append("reflectância 100% (desatualizada — câmera/iluminação mudaram)")
    if status["refl0"] == "missing":
        missing.append("reflectância 0%")
    elif status["refl0"] == "stale":
        missing.append("reflectância 0% (desatualizada — câmera/iluminação mudaram)")
    return missing


def require_calibrations(view_func):
    """Gate de pagina: so libera Data Acquisition se o projeto ativo ja tiver
    as 3 calibracoes feitas (espacial + reflectancia 100%/0%). Chamar DEPOIS
    de @require_project (assume que ja existe projeto ativo)."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        project = _get_active_project(request)
        if project:
            missing = _missing_calibrations(project)
            if missing:
                messages.warning(request,
                    "Complete a calibração antes de adquirir dados — falta: " + ", ".join(missing) + ".")
                return redirect('parameterization')
        return view_func(request, *args, **kwargs)
    return wrapper


def _project_locked(project):
    """True se o projeto ja tem pelo menos 1 aquisicao de dados salva --
    dai pra frente, filtros/camera/iluminacao/calibracoes ficam travados
    (somente leitura) NESSE projeto pra sempre, garantindo que TODA
    aquisicao dele sempre bateu com a MESMA calibracao/parametrizacao (sem
    isso, dava pra mudar exposicao/LED ou recalibrar no meio de uma serie de
    coletas e invalidar silenciosamente dados ja salvos, sem nenhum aviso).
    Pra mudar qualquer parametro depois de travado, o caminho e criar um
    projeto novo (ver project_create, que clona filtros/LEDs/camera do
    projeto de origem pra nao ter que reconfigurar tudo de novo).

    Calculado na hora, nao e um campo no banco -- se o usuario apagar a(s)
    unica(s) aquisicao(oes) do projeto, ele volta a destravar sozinho."""
    if not project:
        return False
    return DataAcquisition.objects.filter(project=project).exists()


def require_unlocked(view_func):
    """Gate de API: recusa (JSON 409) qualquer mudanca de parametrizacao se o
    projeto ativo ja estiver travado (ver _project_locked) -- protege as
    rotas de filtro/camera/LED/calibracao mesmo se alguem chamar a API
    direto, nao so escondendo o controle na tela."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        project = _get_active_project(request)
        if _project_locked(project):
            return JsonResponse({"ok": False,
                "error": "Projeto travado — já tem aquisição de dados salva. Crie um "
                         "projeto novo pra mudar parâmetros de câmera, iluminação ou calibração."},
                status=409)
        return view_func(request, *args, **kwargs)
    return wrapper


# ─────────────────────────────────────────────────────────────
# Nomeacao padrao de tudo que e salvo em projects/ (aquisicoes e capturas de
# parametrizacao): <timestamp>-<projeto>-<rotulo>. Pras capturas de
# parametrizacao (calibracao espacial/reflectancia) o rotulo e fixo por tipo
# -- o nome so muda pelo timestamp entre uma captura e outra do mesmo projeto.
# Pras aquisicoes, o rotulo e o nome da amostra dado pelo usuario.
# ─────────────────────────────────────────────────────────────
def _slugify(value):
    value = (value or "").strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-") or "sem-nome"


def _dated_name(project, label):
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    return f"{stamp}-{_slugify(project.name)}-{_slugify(label)}"

camera = ArducamCamera()

# ─────────────────────────────────────────────────────────────
# Controles V4L2/UVC da camera (Arducam OV9281) -- ajustaveis na tela de
# Parametrizacao (CameraSettings, models.py). Faixas conferidas direto na
# camera com `v4l2-ctl -d /dev/video0 --list-ctrls-menus`.
# ─────────────────────────────────────────────────────────────
CAMERA_CONTROL_RANGES = {
    "brightness": (-64, 64), "contrast": (0, 64), "saturation": (0, 128),
    "hue": (-40, 40), "gamma": (72, 500), "gain": (0, 100),
    "sharpness": (0, 6), "backlight_compensation": (0, 2),
    "power_line_frequency": (0, 2),
    "white_balance_temperature": (2800, 6500),
    "exposure_time_absolute": (1, 5000),
}
CAMERA_INT_FIELDS = list(CAMERA_CONTROL_RANGES.keys())
CAMERA_BOOL_FIELDS = ["white_balance_automatic", "auto_exposure", "exposure_dynamic_framerate"]
# Automatico (WB/exposicao) desligado por padrao -- ligado, a camera reajusta
# cor/exposicao sozinha a cada captura, variando o brilho entre bandas
# diferentes e atrapalhando a comparacao de reflectancia entre elas.
CAMERA_DEFAULTS = {
    "brightness": 0, "contrast": 32, "saturation": 64, "hue": 0, "gamma": 100,
    "gain": 0, "sharpness": 3, "backlight_compensation": 1, "power_line_frequency": 2,
    "white_balance_automatic": False, "white_balance_temperature": 4600,
    "auto_exposure": False, "exposure_time_absolute": 157, "exposure_dynamic_framerate": False,
}


def _clamp(value, lo, hi):
    return max(lo, min(hi, value))


def _ensure_camera_settings(project):
    cs, _ = CameraSettings.objects.get_or_create(project=project)
    return cs


def _camera_settings_json(cs):
    """Serializa pro JS -- mesmos nomes de campo do model."""
    return {field: getattr(cs, field) for field in (CAMERA_INT_FIELDS + CAMERA_BOOL_FIELDS)}


def _camera_settings_v4l2_dict(cs):
    """Monta o dict pronto pra ArducamCamera.apply_controls. white_balance_automatic
    e auto_exposure vem primeiro (dict preserva ordem) -- os valores manuais
    dependentes so entram quando o automatico correspondente esta desligado,
    senao o driver rejeita (controle fica "inactive" com o auto ligado).
    NAO inclui exposure_time_absolute -- esse controle e so por banda agora
    (ver _apply_band_exposure, chamado quando um LED acende); incluir aqui
    faria qualquer save de OUTRO controle (brilho, ganho etc.) sobrescrever
    de volta pro valor antigo a exposicao que estava valendo pra banda acesa
    na stream."""
    values = {
        "white_balance_automatic": cs.white_balance_automatic,
        "auto_exposure": 3 if cs.auto_exposure else 1,   # 3=Aperture Priority, 1=Manual
        "brightness": cs.brightness, "contrast": cs.contrast, "saturation": cs.saturation,
        "hue": cs.hue, "gamma": cs.gamma, "gain": cs.gain, "sharpness": cs.sharpness,
        "backlight_compensation": cs.backlight_compensation,
        "power_line_frequency": cs.power_line_frequency,
        "exposure_dynamic_framerate": cs.exposure_dynamic_framerate,
    }
    if not cs.white_balance_automatic:
        values["white_balance_temperature"] = cs.white_balance_temperature
    return values


def _apply_band_exposure(project, nm):
    """Aplica na camera de verdade (stream ao vivo incluida, se estiver
    ligada) o tempo de exposicao manual configurado pra essa banda --
    chamado sempre que um LED acende no preview (toggle ou slider, ver
    tests_led), pra a imagem ao vivo refletir a MESMA exposicao que vai
    valer quando essa banda for capturada de verdade (calibracao/aquisicao,
    ver _capture_exposure). So faz sentido com a exposicao automatica
    desligada -- ligada, a camera decide sozinha e forcar um valor manual
    aqui so seria sobrescrito de novo no proximo frame (CameraSettings.
    auto_exposure, toggle no card Iluminacao)."""
    if not project:
        return
    cam = CameraSettings.objects.filter(project=project).first()
    if cam and cam.auto_exposure:
        return
    bp = BandParameter.objects.filter(project=project, nm=nm).first()
    exposure = min(bp.exposure_time_absolute if bp else 157, _max_refl_exposure(project))
    camera.apply_controls({"auto_exposure": 1, "exposure_time_absolute": exposure})


def _camera_settings_full_for_driver(cs):
    """Envio completo (inicio de stream, reset) SEM exposure_dynamic_framerate:
    reenviar esse controle com o stream rodando faz a Arducam renegociar e
    derruba o USB. Ele so vai pro driver quando o usuario muda de fato."""
    values = _camera_settings_v4l2_dict(cs)
    values.pop("exposure_dynamic_framerate", None)
    return values


def _apply_camera_settings(project):
    """Envia os controles salvos desse projeto pra camera de verdade. Best
    effort: se a camera nao estiver conectada, so loga -- nunca derruba a
    pagina por causa disso."""
    if not project:
        return True, ""
    cs = _ensure_camera_settings(project)
    ok, err = camera.apply_controls(_camera_settings_full_for_driver(cs))
    if not ok:
        print(f"Falha ao aplicar controles da câmera: {err}")
    return ok, err


# Ha uma unica camera UVC. O browser pode levar alguns instantes para encerrar
# uma conexao MJPEG ao remover o src da tag <img>; sem este controle, um Start
# imediato cria um segundo leitor de /dev/videoN e a Arducam para de responder.
_stream_state_lock = threading.Lock()
_active_stream = None
STREAM_STOP_TIMEOUT = 3.0


def _stop_active_stream():
    """Solicita o fim do stream atual e espera a camera ser liberada."""
    with _stream_state_lock:
        state = _active_stream
    if state is None:
        return True
    state["stop"].set()
    return state["finished"].wait(STREAM_STOP_TIMEOUT)


def _controlled_stream(state):
    """Envolve o gerador da camera e publica quando o release terminou."""
    global _active_stream
    try:
        yield from camera.stream_frames(state["stop"])
    finally:
        state["finished"].set()
        with _stream_state_lock:
            if _active_stream is state:
                _active_stream = None

# ─────────────────────────────────────────────────────────────
# pigpio compartilhado (uma conexao reaproveitada entre requisicoes)
# ─────────────────────────────────────────────────────────────
_pi = pigpio.pi()


def get_pi():
    """Retorna a conexao pigpio, reconectando se caiu (ex.: pigpiod reiniciou).

    O atributo .connected nao detecta um socket quebrado, entao verificamos com
    uma chamada barata; se falhar, refazemos a conexao e reconfiguramos os pinos.
    """
    global _pi, _gpio_ready
    ok = _pi is not None and _pi.connected
    if ok:
        try:
            _pi.get_pigpio_version()   # ping no daemon
        except Exception:
            ok = False
    if not ok:
        try:
            if _pi is not None:
                _pi.stop()
        except Exception:
            pass
        _pi = pigpio.pi()
        _gpio_ready = False            # forca reconfiguracao dos pinos
    _ensure_gpio(_pi)
    return _pi


# ─────────────────────────────────────────────────────────────
# LEDs — 8 canais de alto brilho (drivers PT4115). PWM por software.
# GPIO -> comprimento de onda (nm). 365 no GPIO16 (movido do 18 especial).
# DIM do PT4115: dutycycle 0 = apagado, 255 = brilho maximo.
# ─────────────────────────────────────────────────────────────
LED_BANDS = {
    "365": 16,  # UV
    "400": 19,
    "460": 20,
    "520": 21,
    "590": 22,
    "660": 23,
    "730": 24,
    "850": 25,  # IR
}

# cor aproximada de cada banda (so pra UI)
LED_COLORS = {
    "365": "#7a3cff", "400": "#5b2bd6", "460": "#2b6bff", "520": "#22c55e",
    "590": "#f2c200", "660": "#ef4444", "730": "#b91c1c", "850": "#6b1a1a",
}

# LED_PWM = True  -> brilho por PWM (chaveia; permite dimmer, mas gera crosstalk)
# LED_PWM = False -> liga/desliga puro (sem chaveamento; evita o crosstalk)
# PWM por software p/ controle de brilho (com os pull-downs no DIM, o PWM se
# comporta bem). False = liga/desliga puro. get_all_bands captura sempre em
# brilho cheio (CAPTURE_DC), independente disso.
LED_PWM = True

PWM_FREQ = 1000  # Hz do PWM software dos LEDs (alto o bastante p/ nao piscar)
CAPTURE_DC = 255  # brilho usado nas capturas (get_all_bands)

# Tempo parado com o LED aceso antes de tirar a foto (banda por banda), pra
# dar tempo do LED subir ao brilho maximo e a exposicao/auto-exposure da
# camera estabilizar -- usado tanto na aquisicao de dados quanto na
# calibracao de reflectancia 100% (fotos tem que ser comparaveis).
# capture_stabilized le frames de verdade durante essa espera (camera aberta
# o tempo todo), entao o valor aqui converge de fato -- ajustado pra 5s de
# novo (usuario pediu, 3s nao estava sendo suficiente numa avaliacao mais recente).
LED_STABILIZE_SECONDS = 3

# Tempo de espera pra deixar a exposicao AUTOMATICA convergir de verdade
# antes de usar o frame -- maior que LED_STABILIZE_SECONDS de proposito: o
# algoritmo de auto-exposure sobe aos poucos (nao pula direto pro valor
# final), e ler cedo demais pega ele no meio do caminho, nao convergido (foi
# o que fazia toda banda "descobrir" um valor proximo do teto/5000 em
# param_band_auto_expose mesmo em bandas que deveriam precisar de bem menos).
# Usado tanto la quanto na captura do QR da calibracao espacial (param_geo_frame,
# que forca automatico pra nao depender de exposicao manual mal ajustada) --
# nenhum dos dois roda a cada captura de verdade, entao o tempo extra nao
# pesa no dia a dia.
BAND_AUTO_EXPOSE_SECONDS = 8


# Banda usada pra iluminar o ambiente na calibracao espacial (achar o QR) --
# a caixa e fechada/escura, sem isso o QR nao aparece exposto o suficiente
# pra ser detectado. Nao afeta a medida de mm/px (so precisa dar luz
# suficiente pro detector enxergar), mas a banda importa na pratica: 660nm
# (vermelho) e uma escolha melhor que 365nm (UV, o padrao antigo) pra
# iluminar um QR IMPRESSO EM PAPEL comum -- LED UV costuma ser bem mais
# fraco opticamente que um vermelho no mesmo drive, e lentes/sensores tem
# sensibilidade normalmente pior perto do UV, exigindo exposicao enorme pra
# um retorno de luz ainda fraco (o que factivelmente pode ter sido a causa
# de nao conseguir ler o QR mesmo com exposicao automatica). 660nm tambem
# ja e a banda de referencia visual usada em outras telas (REFL_BASE_BAND).
# O usuario pode trocar a banda na propria tela de Parametrizacao -- isso
# aqui e so o valor padrao/de fabrica.
GEO_CAL_LED_NM = "660"

# ── Calibracao de reflectancia (100%) ──────────────────────────────────
# Captura uma foto por banda; o usuario desenha uma bounding box sobre a foto
# da banda REFL_BASE_BAND (mesma regiao vale pra todas -- camera fixa, so o
# LED muda entre os frames). O resultado (media por banda dentro da bbox) so
# vai pro banco depois que o usuario confirma a selecao (param_reflectance_compute).
REFL_BASE_BAND = "660"  # banda (visivel) mostrada na UI p/ desenhar a bbox
_reflectance_capture = {}          # {"session": str, "frames": {nm: ndarray}}
_reflectance_lock = threading.Lock()

# Faixa MINIMA (branco - escuro, em niveis de cinza 0-255) pra confiar numa
# banda calibrada. Abaixo disso, o LED daquela banda nao esta entregando luz
# suficiente no alvo branco (visto na pratica: 590/660/730nm com uma faixa
# de 4-12 contra 84-97 nas bandas boas) -- normalizar/calcular reflectancia
# com um denominador desse tamanho amplifica ruido do sensor (~1-2 niveis de
# cinza) em dezenas de vezes, produzindo imagem normalizada em ruido
# colorido/estatico (nada a ver com a cena) e reflectancia em % sem sentido
# (chegou a 1458% num ROI real). Bandas abaixo desse minimo NAO sao
# normalizadas/tem reflectancia calculada -- ficam so com o valor bruto, ate
# a calibracao (ou o hardware por tras dela) melhorar.
MIN_REFLECTANCE_RANGE = 15

# Teto REAL desta camera (Arducam OV9281, imagem em cinza): estoura em ~243,
# nao em 255 (medido 2026-12-07: PTFE estourado = 243 cravado na placa inteira,
# nos dois modos de captura). Media bruta acima de SATURATION_RAW_THRESHOLD
# conta como SATURADO -- nao e "muito claro", e clipado/sem informacao real.
# Era 250 ate 2026-12-07, acima do teto: nada nunca era marcado como saturado.
SENSOR_CEILING_RAW = 243
SATURATION_RAW_THRESHOLD = 240

# Branco de referencia (PTFE) ideal: alto, mas longe do teto. Acima de
# WHITE_HIGH_RAW a calibracao 100% avisa (perto de estourar = reflectancia
# superestimada); o ajuste automatico mira PTFE_TARGET_RAW no p95 da placa.
WHITE_HIGH_RAW = 225
PTFE_TARGET_RAW = 205
PTFE_TOLERANCE_RAW = 10
PTFE_METRIC_PERCENTILE = 95
PTFE_MAX_ITERATIONS = 6
PTFE_SETTLE_SECONDS = 0.8      # depois de trocar a exposicao (LED ja estabilizado)
PTFE_MJPG_MAX_EXPOSURE = 100   # no MJPG nada acima de ~10 ms muda o brilho
PTFE_START_MAX_EXPOSURE = 100  # 1o chute no maximo 10 ms: comecar estourado custa fotos
PTFE_LED_BUDGET_SECONDS = 4.5  # aceso por ciclo (< LED_MAX_ON_SECONDS, com folga)
PTFE_LED_REST_SECONDS = 3.0    # apagado entre um ciclo e outro da mesma banda
PTFE_BAND_MAX_SECONDS = 20.0   # tempo maximo procurando por banda (fica com o melhor ate ali)

# Padrao de reflectancia do app (decisao do usuario, 2026-10-12): todo pixel e
# limitado a 0-100% ANTES de qualquer media -- o branco de referencia e o teto.
# Vale igual pras imagens (calibrated/, rgb, export), pras medicoes (Calcular
# ROIs, curva espectral), nos dois modos de calibracao -- o SAM fica de fora
# (so acha contornos, ver _reflectance_cube). Substitui a
# regra antiga (media sem corte + descarte acima de 110%). Semente SATURADA no
# sensor (foto crua >= SATURATION_RAW_THRESHOLD) continua descartada: ali o
# valor real e desconhecido.

# ultimo brilho "ligado" de cada banda, pra o toggle restaurar
_led_last = {}


# Nenhum LED fica aceso CONTINUAMENTE por mais que isso (exigencia do usuario,
# 2026-12-07). Toda rotina foi desenhada pra ficar abaixo (captura ~3 s por
# banda); _led_set ainda arma um desligamento forcado como rede de seguranca --
# conta desde o momento em que a banda ACENDEU (reacender/mudar o brilho com
# ela ja acesa NAO reinicia a contagem).
LED_MAX_ON_SECONDS = 5.0
_led_on_since = {}       # pin -> time.monotonic() de quando acendeu
_led_guard_timers = {}   # pin -> threading.Timer do desligamento forcado
_led_guard_lock = threading.Lock()


def _led_write(pi, pin, dc):
    if LED_PWM:
        pi.set_PWM_dutycycle(pin, dc)
    else:
        pi.write(pin, 1 if dc > 0 else 0)


def _led_guard_off(pi, pin, since):
    with _led_guard_lock:
        if _led_on_since.get(pin) != since:
            return   # ja apagou (e talvez reacendeu) nesse meio tempo
        _led_on_since.pop(pin, None)
        _led_guard_timers.pop(pin, None)
    try:
        _led_write(pi, pin, 0)
    finally:
        print(f"LED do pino {pin} apagado a forca: {LED_MAX_ON_SECONDS:g} s aceso sem parar")


def _led_set(pi, pin, dc):
    """Aplica dc (0-255) numa banda. Em modo nao-PWM, qualquer dc>0 = full on.
    Garante LED_MAX_ON_SECONDS: ao acender, arma o desligamento forcado."""
    _led_write(pi, pin, dc)
    with _led_guard_lock:
        if dc > 0:
            if pin not in _led_on_since:
                since = time.monotonic()
                _led_on_since[pin] = since
                t = threading.Timer(LED_MAX_ON_SECONDS, _led_guard_off, args=(pi, pin, since))
                t.daemon = True
                _led_guard_timers[pin] = t
                t.start()
        else:
            _led_on_since.pop(pin, None)
            t = _led_guard_timers.pop(pin, None)
            if t:
                t.cancel()


def _led_on_seconds(pin):
    """Ha quantos segundos essa banda esta acesa sem parar (0 se apagada)."""
    with _led_guard_lock:
        since = _led_on_since.get(pin)
    return time.monotonic() - since if since else 0.0


# ── Auto-desligamento das bandas NO SERVIDOR ──────────────────────────
# O contador visual nas telas e so feedback; quem GARANTE o desligamento e
# este timer aqui, porque ele roda no processo do Django, independente da
# aba do navegador estar aberta, em foco, ou o notebook ter dormido no meio
# do caminho. Mantenha LED_AUTO_OFF_SECONDS igual ao COUNTDOWN_START do JS
# (tests.html e parameterization.html) pra tela e servidor baterem.
LED_AUTO_OFF_SECONDS = 3
_led_off_timers = {}              # nm -> threading.Timer pendente
_led_timer_lock = threading.Lock()  # protege o dict acima


def _cancel_led_off(nm):
    with _led_timer_lock:
        t = _led_off_timers.pop(nm, None)
    if t is not None:
        t.cancel()


def _auto_off_led(nm, pin):
    """Alvo do threading.Timer -- roda numa thread propria do processo do
    Django, nao depende de nenhum navegador estar aberto."""
    with _led_timer_lock:
        _led_off_timers.pop(nm, None)
    pi = get_pi()
    _led_set(pi, pin, 0)
    print(f"{nm}nm -> desligado automaticamente (timeout de {LED_AUTO_OFF_SECONDS}s)")


def _schedule_led_off(nm, pin):
    """(Re)agenda o desligamento automatico dessa banda daqui a
    LED_AUTO_OFF_SECONDS. Chamar de novo antes disso reinicia a contagem."""
    _cancel_led_off(nm)
    t = threading.Timer(LED_AUTO_OFF_SECONDS, _auto_off_led, args=(nm, pin))
    t.daemon = True
    with _led_timer_lock:
        _led_off_timers[nm] = t
    t.start()

# ─────────────────────────────────────────────────────────────
# Motor de passo (DRV8825) — portado do motor_web_raspberry.py p/ pigpio
# ─────────────────────────────────────────────────────────────
STEP_PIN = 13
DIR_PIN = 6
EN_PIN = 5     # LOW = habilitado | HIGH = bobinas desligadas
LIMIT_PIN = 26  # fim de curso, ativo em LOW (pull-up)

STEPS_PER_REV = 200
DEGREES_PER_MOVE = 18
STEP_HALF_US = 1200  # meia-largura do pulso STEP em microssegundos (via wave)

# Homing (botao "Posicionar"): vai ATE o fim de curso no sentido horario, em
# velocidade NORMAL (wave/timing de hardware, sem travadinha), checando o switch
# durante o movimento e parando na hora que aciona.
HOME_DIR_HORARIO = True   # sentido que leva ao fim de curso (validado)
HOME_HALF_US = 2000       # meia-largura do passo no homing (us) -> ~250 passos/s: suave
                          # (wave, sem travadinha) e mais devagar que os filtros p/ margem
HOME_BATCH = 20           # passos por lote de wave (checa o switch durante o lote)
MAX_HOME_STEPS = 4000     # trava de seguranca: aborta se nao achar o switch nesse limite

# Seguranca: nunca girar o motor com LED aceso ou a camera com o device aberto
# (vibra a bancada durante uma exposicao/medida). Toda rotina que MOVE o motor
# chama isso primeiro.
MOTOR_SAFETY_DELAY = 3  # segundos parado, com tudo desligado, antes de girar


def _prepare_motor_move(pi):
    """So espera os MOTOR_SAFETY_DELAY segundos se havia algo aceso/ativo pra
    desligar -- jog repetido com tudo ja apagado nao fica travando a toa."""
    was_lit = any(_led_dc(pi, pin) > 0 for pin in LED_BANDS.values())
    was_streaming = _active_stream is not None

    for nm in LED_BANDS:
        _cancel_led_off(nm)
    for pin in LED_BANDS.values():
        _led_set(pi, pin, 0)
    _stop_active_stream()

    if was_lit or was_streaming:
        time.sleep(MOTOR_SAFETY_DELAY)


_motor_pos = 0.0
_motor_lock = threading.Lock()

_gpio_ready = False


def _ensure_gpio(pi):
    """Configura pinos de LED (PWM) e do motor uma unica vez."""
    global _gpio_ready
    if _gpio_ready or not pi.connected:
        return
    # LEDs: prepara PWM (se habilitado) ou saida simples, apagados
    for pin in LED_BANDS.values():
        if LED_PWM:
            pi.set_PWM_frequency(pin, PWM_FREQ)
            pi.set_PWM_range(pin, 255)
        else:
            pi.set_mode(pin, pigpio.OUTPUT)
            pi.write(pin, 0)
    # Motor: EN comeca em HIGH (desabilitado), STEP/DIR em LOW
    pi.set_mode(STEP_PIN, pigpio.OUTPUT)
    pi.set_mode(DIR_PIN, pigpio.OUTPUT)
    pi.set_mode(EN_PIN, pigpio.OUTPUT)
    pi.set_mode(LIMIT_PIN, pigpio.INPUT)
    pi.set_pull_up_down(LIMIT_PIN, pigpio.PUD_UP)
    pi.write(STEP_PIN, 0)
    pi.write(DIR_PIN, 0)
    pi.write(EN_PIN, 1)
    _gpio_ready = True


def _limit_triggered(pi):
    return pi.read(LIMIT_PIN) == 0  # ativo em LOW


def _pos_steps():
    """Posicao atual em passos (a partir do fim de curso)."""
    return round(_motor_pos / 360.0 * STEPS_PER_REV)


def _girar_nolock(pi, horario, passos):
    """Move `passos` via wave (timing de hardware). SEM lock (uso interno)."""
    global _motor_pos
    if passos <= 0:
        return
    pi.write(DIR_PIN, 0 if horario else 1)  # DIR invertido p/ bater com os rotulos
    pi.write(EN_PIN, 0)   # habilita
    time.sleep(0.002)     # settle do enable antes de pulsar
    sent = 0
    try:
        pi.wave_clear()
        pulses = []
        for _ in range(passos):
            pulses.append(pigpio.pulse(1 << STEP_PIN, 0, STEP_HALF_US))  # STEP alto
            pulses.append(pigpio.pulse(0, 1 << STEP_PIN, STEP_HALF_US))  # STEP baixo
        pi.wave_add_generic(pulses)
        wid = pi.wave_create()
        pi.wave_send_once(wid)
        while pi.wave_tx_busy():
            time.sleep(0.001)
        pi.wave_delete(wid)
        sent = passos
    finally:
        pi.write(EN_PIN, 1)   # desabilita sempre
        delta = sent / STEPS_PER_REV * 360.0
        _motor_pos += delta if horario else -delta


def girar(pi, horario, passos):
    """Gira o motor (com lock). EN sempre volta pra HIGH no fim."""
    with _motor_lock:
        _girar_nolock(pi, horario, passos)


def _home_nolock(pi):
    """Vai ate o fim de curso no sentido HOME_DIR_HORARIO em velocidade normal
    (waves), checando o switch durante o movimento e parando na hora. Zera a
    posicao. Retorna True se achou. SEM lock."""
    global _motor_pos
    pi.write(DIR_PIN, 0 if HOME_DIR_HORARIO else 1)
    pi.write(EN_PIN, 0)
    time.sleep(0.002)
    found = _limit_triggered(pi)
    n = 0
    try:
        while not found and n < MAX_HOME_STEPS:
            pi.wave_clear()
            pulses = []
            for _ in range(HOME_BATCH):
                pulses.append(pigpio.pulse(1 << STEP_PIN, 0, HOME_HALF_US))
                pulses.append(pigpio.pulse(0, 1 << STEP_PIN, HOME_HALF_US))
            pi.wave_add_generic(pulses)
            wid = pi.wave_create()
            pi.wave_send_once(wid)
            while pi.wave_tx_busy():
                if _limit_triggered(pi):
                    pi.wave_tx_stop()      # para na hora que o switch aciona
                    found = True
                    break
                time.sleep(0.0005)
            pi.wave_delete(wid)
            n += HOME_BATCH
    finally:
        pi.write(EN_PIN, 1)  # desabilita sempre
    if found:
        _motor_pos = 0.0     # referencia
    return found


class FilterMoveError(Exception):
    pass


def _goto_filter_nolock(pi, target_steps, home):
    """Leva a roda ate `target_steps` (FilterPosition.steps -- passos a partir
    do fim de curso, negativos = sentido contrario ao homing). home=True vai
    primeiro ao fim de curso (a PRIMEIRA posicao de uma rotina sempre faz
    isso, pra partir de uma referencia certa); home=False anda so a DIFERENCA
    a partir da posicao atual (A -> B direto, sem voltar ao fim de curso).
    Chamar com _motor_lock, LEDs apagados e a camera fechada."""
    if home and not _home_nolock(pi):
        raise FilterMoveError("Fim de curso não encontrado — verifique a roda de filtros.")
    delta = int(target_steps) - _pos_steps()
    if delta:
        # horario aumenta a posicao (vai pro lado do fim de curso)
        _girar_nolock(pi, delta > 0, abs(delta))


def _goto_filter(pi, filter_pos, home):
    """_goto_filter_nolock com toda a seguranca em volta: apaga LEDs (espera
    MOTOR_SAFETY_DELAY so se havia algo aceso), fecha a camera e trava o motor."""
    _prepare_motor_move(pi)
    camera.release()
    with _motor_lock:
        _goto_filter_nolock(pi, filter_pos.steps, home)
    time.sleep(0.3)  # deixa a vibracao da roda assentar antes de fotografar


def _empty_filter(project):
    """FilterPosition do filtro Vazio do projeto (ver _empty_filter_index)."""
    _ensure_param_rows(project)
    return FilterPosition.objects.get(project=project, index=_empty_filter_index(project))


# ─────────────────────────────────────────────────────────────
# Views basicas
# ─────────────────────────────────────────────────────────────
@login_required
def index(request):
    projects = _visible_projects(request)
    active_project = _get_active_project(request)

    missing_calibrations = []
    calib_status = {"geo": "missing", "refl": "missing", "refl0": "missing"}
    stats = None
    recent_acquisitions = []
    refl_chart = []
    refl0_chart = []
    if active_project:
        calib_status = _calibration_status(active_project)
        missing_calibrations = _missing_calibrations(active_project, status=calib_status)

        acqs_qs = DataAcquisition.objects.filter(project=active_project).select_related('annotation')
        total_acq = acqs_qs.count()
        annotated = 0
        for acq in acqs_qs:
            ann = getattr(acq, 'annotation', None)
            if ann and (ann.boxes or ann.ellipses or ann.polygons or ann.points):
                annotated += 1
        roi_count = ROIMeasurement.objects.filter(project=active_project).count()
        stats = {"total_acq": total_acq, "annotated": annotated, "roi_count": roi_count}

        for acq in acqs_qs.order_by('-created')[:5]:
            recent_acquisitions.append({
                "id": acq.id, "name": acq.name or f"Aquisição {acq.id}",
                "created": acq.created, "thumb_url": _acquisition_ref_image_url(acq),
            })

        refl = ReflectanceCalibration.objects.filter(project=active_project).first()
        if refl:
            refl_chart = [{"nm": nm, "color": LED_COLORS[nm], "value": refl.means[nm]}
                          for nm in LED_BANDS if refl.means.get(nm) is not None]

        refl0 = ReflectanceZeroCalibration.objects.filter(project=active_project).first()
        if refl0:
            refl0_chart = [{"nm": nm, "color": LED_COLORS[nm], "value": refl0.means[nm]}
                           for nm in LED_BANDS if refl0.means.get(nm) is not None]

    # so decorativo (animacao "equalizador" no hero) -- nao depende de projeto ativo
    hero_bands = [{"nm": nm, "color": LED_COLORS[nm]} for nm in LED_BANDS]

    return render(request, "pages/index.html", {
        "projects": projects, "active_project": active_project,
        "missing_calibrations": missing_calibrations, "calib_status": calib_status, "stats": stats,
        "recent_acquisitions": recent_acquisitions, "refl_chart": refl_chart, "refl0_chart": refl0_chart,
        "hero_bands": hero_bands,
    })


@login_required
def video_feed(request):
    global _active_stream
    # Protege tambem contra uma reconexao automatica do browser sem Stop.
    if not _stop_active_stream():
        return JsonResponse({"ok": False,
                             "error": "O stream anterior ainda está encerrando."}, status=503)
    # stream no MESMO formato das capturas do projeto: no YUYV a prévia mostra
    # o brilho real da exposição escolhida (no MJPG ela é cortada em ~10 ms)
    _use_capture_mode(_get_active_project(request))
    _apply_camera_settings(_get_active_project(request))
    state = {"stop": threading.Event(), "finished": threading.Event()}
    with _stream_state_lock:
        _active_stream = state
    return StreamingHttpResponse(
        _controlled_stream(state),
        content_type='multipart/x-mixed-replace; boundary=frame')


@login_required
def video_feed_stop(request):
    """Encerra explicitamente o MJPEG e so responde apos liberar a camera."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    stopped = _stop_active_stream()
    if not stopped:
        return JsonResponse({"ok": False,
                             "error": "A câmera não encerrou o stream a tempo."}, status=503)
    return JsonResponse({"ok": True})


@csrf_exempt
def img_segmentation(request):
    if request.method == "POST":
        data_url = request.POST.get("imagem")
        fmt, imgstr = data_url.split(';base64,')
        ext = fmt.split('/')[-1]
        data = ContentFile(base64.b64decode(imgstr), name='sample_selected.' + ext)
        from django.conf import settings
        path = os.path.join(settings.MEDIA_ROOT, data.name)
        with open(path, 'wb') as f:
            f.write(data.read())
        return JsonResponse({"status": "ok", "url": f"{settings.MEDIA_URL}{data.name}"})
    return JsonResponse({"status": "erro"})


# ─────────────────────────────────────────────────────────────
# Pagina de tests (painel unico)
# ─────────────────────────────────────────────────────────────
@login_required
def tests(request):
    project = _get_active_project(request)
    intensity = {b.nm: b.intensity for b in BandParameter.objects.filter(project=project)} if project else {}
    bands = [{"nm": nm, "pin": pin, "color": LED_COLORS[nm], "intensity": intensity.get(nm, 0)}
             for nm, pin in LED_BANDS.items()]
    return render(request, "pages/tests.html", {"bands": bands})


# ─────────────────────────────────────────────────────────────
# API JSON usada pelo painel (fetch)
# ─────────────────────────────────────────────────────────────
def _led_dc(pi, pin):
    try:
        if LED_PWM:
            return int(pi.get_PWM_dutycycle(pin))
        return 255 if pi.read(pin) else 0
    except Exception:
        return 0


@login_required
def tests_status(request):
    """Estado atual de tudo, pro polling do painel."""
    pi = get_pi()
    leds = {nm: _led_dc(pi, pin) for nm, pin in LED_BANDS.items()}
    return JsonResponse({
        "leds": leds,
        "motor": {"pos": round(_motor_pos, 1), "steps": _pos_steps(),
                  "limit": _limit_triggered(pi)},
    })


@login_required
def tests_led(request):
    """Controla uma banda. Params: band, e (action=toggle | brightness=0-255).
    Sempre que a banda acaba ACESA, aplica na camera (stream ao vivo
    incluida) o tempo de exposicao manual configurado pra ELA -- ver
    _apply_band_exposure."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    nm = request.POST.get('band')
    pin = LED_BANDS.get(nm)
    if pin is None:
        return JsonResponse({"error": "banda invalida"}, status=400)

    project = _get_active_project(request)
    pi = get_pi()
    if 'brightness' in request.POST:
        dc = max(0, min(255, int(request.POST.get('brightness'))))
        _led_set(pi, pin, dc)
        if dc > 0:
            _led_last[nm] = dc
    else:  # toggle
        if _led_dc(pi, pin) > 0:
            _led_set(pi, pin, 0)
        else:
            # a intensidade CONFIGURADA (BandParameter, tela de Parametrizacao)
            # sempre ganha -- _led_last (ultimo brilho usado via slider nessa
            # mesma execucao do servidor) e so um fallback pra quando nao tem
            # projeto ativo/banda configurada (ex.: tests.html sem projeto
            # selecionado), senao um valor salvo antigo em memoria ficava
            # preso na frente da configuracao de verdade pro resto do processo.
            configured = BandParameter.objects.filter(project=project, nm=nm).values_list(
                'intensity', flat=True).first()
            dc = configured if configured is not None else _led_last.get(nm, 255)
            _led_set(pi, pin, dc)

    dc_now = _led_dc(pi, pin)
    if dc_now > 0:
        _schedule_led_off(nm, pin)  # (re)agenda o auto-off no servidor
        _apply_band_exposure(project, nm)
    else:
        _cancel_led_off(nm)         # ja apagada -> sem timer pendente

    print(f"{nm}nm -> dc={dc_now}")
    return JsonResponse({"band": nm, "dc": dc_now})


@login_required
def tests_leds_off(request):
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    pi = get_pi()
    for nm, pin in LED_BANDS.items():
        _led_set(pi, pin, 0)
        _cancel_led_off(nm)
    print("Turn off all leds!")
    return JsonResponse({"ok": True})


@login_required
def tests_motor(request):
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    horario = (request.POST.get('dir') == 'cw')
    passos = round(DEGREES_PER_MOVE * STEPS_PER_REV / 360.0)
    pi = get_pi()
    _prepare_motor_move(pi)
    girar(pi, horario, passos)
    return JsonResponse({"pos": round(_motor_pos, 1), "limit": _limit_triggered(pi)})


@login_required
def tests_motor_reset(request):
    global _motor_pos
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    _motor_pos = 0.0
    return JsonResponse({"pos": 0.0})


@login_required
def tests_capture(request):
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    action = request.POST.get('action')
    pi = get_pi()

    if action == 'get_frame':
        now = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        camera.save_frame(filename=f"capture_{now}.png")
        return JsonResponse({"ok": True, "mode": "frame"})

    if action == 'get_all_bands':
        # apaga tudo, captura banda por banda em brilho cheio, apaga de novo
        for nm in LED_BANDS:
            _cancel_led_off(nm)  # evita apagar a banda no meio da exposicao
        for pin in LED_BANDS.values():
            _led_set(pi, pin, 0)
        now = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        for nm, pin in LED_BANDS.items():
            _led_set(pi, pin, CAPTURE_DC)
            time.sleep(0.2)  # estabiliza LED/exposicao
            camera.save_frame(filename=f"{nm}nm_{now}.png", folder=f"captures_{now}")
            _led_set(pi, pin, 0)
        return JsonResponse({"ok": True, "mode": "all_bands", "folder": f"captures_{now}"})

    return JsonResponse({"error": "acao invalida"}, status=400)


# ─────────────────────────────────────────────────────────────
# Parametrizacao (filtros + intensidade das bandas) — salva no banco
# ─────────────────────────────────────────────────────────────
# Posicoes de filtro calibradas fisicamente na bancada (passos a partir do
# fim de curso) -- viram o DEFAULT DE FABRICA do software: um projeto novo
# (ou o banco reconstruido do zero) ja nasce com essas posicoes, sem precisar
# rejogar o motor manualmente pra redescobrir onde cada filtro fica. So valem
# na CRIACAO da linha (get_or_create abaixo) -- editar aqui nao muda projeto
# ja existente, so o que for criado dai em diante.
FILTER_DEFAULTS = {
    1: {"name": "Vazio", "steps": -125},
    2: {"name": "Passa Alta 420nm", "steps": -500},
    3: {"name": "Passa Alta 650nm", "steps": -875},
    4: {"name": "Passa Alta 670nm", "steps": -1250},
    5: {"name": "Passa Alta 700nm", "steps": -1625},
    6: {"name": "Passa Alta 720nm", "steps": -2000},
}

# Intensidade default das 8 bandas de LED (0-255, PWM dutycycle): nasce em
# 100% de brilho, mesma logica do FILTER_DEFAULTS acima -- so vale na CRIACAO
# da linha, editar aqui nao muda projeto ja existente.
BAND_DEFAULT_INTENSITY = 255


def _ensure_param_rows(project):
    """Garante 6 filtros e as 8 bandas no banco PRA ESSE PROJETO (idempotente).
    Os 6 filtros nascem com FILTER_DEFAULTS. Bandas nascem em BAND_DEFAULT_INTENSITY (100%) --
    projetos clonados de outro nunca passam por aqui vazios, ver
    _clone_param_rows em project_create."""
    for i in range(1, 7):
        FilterPosition.objects.get_or_create(project=project, index=i,
                                             defaults=FILTER_DEFAULTS.get(i, {}))
    for order, nm in enumerate(LED_BANDS):
        BandParameter.objects.get_or_create(project=project, nm=nm,
                                            defaults={"order": order, "intensity": BAND_DEFAULT_INTENSITY})
    # Rotina de analise: todo projeto comeca com a etapa padrao de
    # reflectancia (todos os LEDs, sem filtro). So entra se o projeto nao
    # tiver NENHUMA etapa -- rotina clonada de outro projeto fica como veio.
    if not RoutineStep.objects.filter(project=project).exists():
        RoutineStep.objects.create(project=project, order=1, led=ROUTINE_LED_ALL,
                                   filter_index=_empty_filter_index(project))


def _empty_filter_index(project):
    """Posicao do filtro "Vazio" (sem filtro) do projeto, pelo nome; 1 se
    nenhuma posicao tiver esse nome (no FILTER_DEFAULTS o Vazio e a 1)."""
    f = FilterPosition.objects.filter(project=project, name__iexact="vazio").order_by("index").first()
    return f.index if f else 1


def _band_capture_params(project):
    """dict nm -> BandParameter (garante as 8 linhas antes). Usado em toda
    captura de verdade (reflectancia 100%/0% e aquisicao) pra cada banda usar
    o brilho de LED e a exposicao manual configurados pra ELA na tela de
    Parametrizacao -- ver BandParameter.exposure_time_absolute."""
    _ensure_param_rows(project)
    return {b.nm: b for b in BandParameter.objects.filter(project=project)}


REFL_YUYV_MAX_EXPOSURE = 400   # 40 ms: acima disso a camera nao clareia mais (medido)
REFL_MJPG_MAX_EXPOSURE = 5000  # campo livre no modo antigo (na pratica vira ~10 ms)


def _is_yuyv(project):
    return bool(project) and project.capture_mode == Project.CaptureMode.YUYV


def _max_refl_exposure(project):
    """Maior exposicao (0,1 ms) aceita pra reflectancia nesse projeto."""
    return REFL_YUYV_MAX_EXPOSURE if _is_yuyv(project) else REFL_MJPG_MAX_EXPOSURE


def _use_capture_mode(project):
    """Poe a camera no formato do projeto (ver Project.capture_mode) antes de
    stream/captura de reflectancia."""
    camera.set_fourcc("YUYV" if _is_yuyv(project) else "MJPG")


def exposure_units_to_ms_str(units):
    """Exposicao da camera (exposure_time_absolute, unidades de 0,1 ms) ->
    texto em ms pra tela, ex.: 157 -> "15.7", 5000 -> "500"."""
    return f"{units / 10:.1f}".rstrip("0").rstrip(".")


def _capture_exposure(cam, bp):
    """Exposicao a usar numa captura de verdade: None (automatico) se o
    toggle "Exposicao automatica" (CameraSettings.auto_exposure, card
    Iluminacao) estiver ligado -- nesse caso TODAS as bandas ignoram seu
    BandParameter.exposure_time_absolute e a camera decide sozinha, banda a
    banda. Desligado (padrao), usa o tempo manual configurado pra essa banda."""
    if cam and cam.auto_exposure:
        return None
    if not bp:
        return None
    return min(bp.exposure_time_absolute, _max_refl_exposure(cam.project if cam else None))


@login_required
@require_project
def parameterization(request):
    project = _get_active_project(request)
    _ensure_param_rows(project)
    filters = list(FilterPosition.objects.filter(project=project))
    bparams = {b.nm: b for b in BandParameter.objects.filter(project=project)}
    bands = [{"nm": nm, "color": LED_COLORS[nm],
              "intensity": bparams[nm].intensity if nm in bparams else 0,
              "exposure_time_absolute": bparams[nm].exposure_time_absolute if nm in bparams else 157}
             for nm in LED_BANDS]
    for b in bands:
        # a tela mostra em ms; banco/camera seguem em unidades de 0,1 ms.
        # String com ponto (nao virgula) -- o <input type=number> nao aceita
        # o numero localizado em pt-BR.
        b["exposure_ms"] = exposure_units_to_ms_str(b["exposure_time_absolute"])
    cal = GeometricCalibration.objects.filter(project=project).first()   # calibracao mais recente DESSE projeto
    refl = ReflectanceCalibration.objects.filter(project=project).first()
    refl0 = ReflectanceZeroCalibration.objects.filter(project=project).first()
    cam = _ensure_camera_settings(project)
    _apply_camera_settings(project)   # garante que o hardware reflita o que esta salvo
    refl_stale, refl0_stale = _reflectance_stale(project)
    # imagens de referencia (banda unica) exibidas com o colormap nipy_spectral;
    # a do QR (cal.image) fica de fora de proposito, ver _spectral_url
    refl_image_url = _spectral_url(refl.image.url) if refl and refl.image else ""
    refl0_image_url = _spectral_url(refl0.image.url) if refl0 and refl0.image else ""
    return render(request, "pages/parameterization.html",
                  {"filters": filters, "bands": bands, "cal": cal, "refl": refl, "refl0": refl0,
                   "cam": cam, "project": project, "led_stabilize_seconds": LED_STABILIZE_SECONDS,
                   "refl_stale": refl_stale, "refl0_stale": refl0_stale,
                   "refl_image_url": refl_image_url, "refl0_image_url": refl0_image_url,
                   "refl_mode": project.refl_mode, "pixel_cal_ok": _pixel_cal_ok(refl, refl0),
                   "locked": _project_locked(project),
                   "routine_steps": [{"led": s.led, "filter": s.filter_index, "exposure_ms": s.exposure_ms}
                                     for s in RoutineStep.objects.filter(project=project)],
                   "empty_filter_index": _empty_filter_index(project),
                   "capture_yuyv": _is_yuyv(project),
                   "capture_mode_label": project.get_capture_mode_display(),
                   "refl_max_exposure_units": _max_refl_exposure(project),
                   "refl_max_exposure_ms": exposure_units_to_ms_str(_max_refl_exposure(project)),
                   "fluor_default_exposure_ms": FLUOR_DEFAULT_EXPOSURE_MS,
                   "fluor_max_exposure_ms": FLUOR_MAX_EXPOSURE_MS,
                   "fluor_frame_max_ms": ArducamCamera.FLUOR_FRAME_MAX / 10,
                   "led_cutoff_margin_nm": LED_CUTOFF_MARGIN_NM,
                   "has_refl_calibration": bool(refl or refl0),
                   "white_warnings": _white_warnings(refl.means) if refl else [],
                   "white_high_raw": WHITE_HIGH_RAW, "ptfe_target_raw": PTFE_TARGET_RAW,
                   "fluor_scale_rows": _fluor_scale_rows(project)})


def _fluor_scale_rows(project):
    """Canais de fluorescencia do projeto (rotina + aquisicoes ja salvas) com
    a escala de exibicao atual -- linhas do cartao da Parametrizacao."""
    if not project:
        return []
    _ensure_fluor_scales(project)
    rows, seen = [], set()
    n_by_key = {}
    for acq in DataAcquisition.objects.filter(project=project).exclude(folder=""):
        for m in (acq.fluorescence or []):
            n_by_key[m["key"]] = n_by_key.get(m["key"], 0) + 1
            if m["key"] not in seen:
                seen.add(m["key"])
                rows.append({"key": m["key"], "label": _fluor_label(m)})
    for e in _routine_fluor_plan(project):
        if e["key"] not in seen:
            seen.add(e["key"])
            rows.append({"key": e["key"], "label": _fluor_label(e)})
    for r in rows:
        r["scale"] = _fluor_scale_of(project, r["key"])
        r["n"] = n_by_key.get(r["key"], 0)
    return rows


@login_required
def param_fluor_scale(request):
    """Escala de EXIBICAO da fluorescencia por canal (Project.fluor_scale).
    Body: {"scales": {key: numero | null}} -- null = automatica (maior p99,9
    das aquisicoes salvas, com folga). So muda as imagens (PNGs regravados),
    nunca os valores medidos -- por isso NAO e travado junto com o projeto."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    data = (json.loads(request.body or "{}")).get("scales") or {}
    scales = dict(project.fluor_scale or {})
    changed = []
    for key, val in data.items():
        if not re.fullmatch(r"\d+_[A-Za-z0-9]+", str(key)):
            continue
        if val in (None, ""):
            new = _fluor_auto_scale(project, key)
            if new is None:
                scales.pop(key, None)   # sem aquisicao ainda: define na 1a
        else:
            try:
                new = float(val)
            except (TypeError, ValueError):
                return JsonResponse({"ok": False, "error": f"Escala inválida em {key}."}, status=400)
            if not (0 < new <= 1e7):
                return JsonResponse({"ok": False, "error": f"Escala de {key} fora da faixa (maior que 0)."}, status=400)
        if new is not None and scales.get(key) != new:
            scales[key] = new
            changed.append(key)
    project.fluor_scale = scales
    project.save(update_fields=["fluor_scale"])
    _rerender_fluor_pngs(project, changed)
    return JsonResponse({"ok": True, "scales": scales, "changed": changed})


@login_required
@require_unlocked
def param_capture_mode(request):
    """Troca o modo de captura da reflectancia (Project.capture_mode). So
    enquanto o projeto nao tem aquisicao (require_unlocked). As calibracoes
    100%/0% feitas no outro modo deixam de valer (brilho diferente) e sao
    apagadas; exposicoes das bandas acima do novo limite sao cortadas nele."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    mode = (json.loads(request.body or "{}")).get("mode")
    if mode not in Project.CaptureMode.values:
        return JsonResponse({"ok": False, "error": "Modo inválido."}, status=400)
    if mode == project.capture_mode:
        return JsonResponse({"ok": True, "mode": mode, "cleared": False})
    with transaction.atomic():
        cleared = (ReflectanceCalibration.objects.filter(project=project).delete()[0]
                   + ReflectanceZeroCalibration.objects.filter(project=project).delete()[0]) > 0
        project.capture_mode = mode
        project.save(update_fields=["capture_mode"])
        top = _max_refl_exposure(project)
        BandParameter.objects.filter(project=project, exposure_time_absolute__gt=top).update(
            exposure_time_absolute=top, updated=timezone.now())
    _use_capture_mode(project)
    return JsonResponse({"ok": True, "mode": mode, "cleared": cleared})


# ── Rotina de analise: reflectancia x fluorescencia ──────────────────────────
# Etapa com filtro "Vazio" = reflectancia (as 8 bandas, calibradas com o
# branco/escuro -- a etapa 1, obrigatoria). Etapa com qualquer outro filtro =
# FLUORESCENCIA: o filtro passa-alta bloqueia a luz do LED e so deixa passar a
# emissao (comprimento de onda maior). Nao da pra dividir pelo branco (o alvo
# branco nao fluoresce -> divide por ~0); o valor salvo e (aceso - escuro)
# por segundo de exposicao, ver _capture_fluorescence.
FLUOR_DEFAULT_EXPOSURE_MS = 500
FLUOR_MAX_EXPOSURE_MS = 10000
# LED a menos de LED_CUTOFF_MARGIN_NM do corte do filtro (ou acima dele) nao
# mede fluorescencia: a propria luz do LED (que tem cauda espectral) passa
# pelo filtro. A tela avisa; a captura nao bloqueia (pode ser teste proposital).
LED_CUTOFF_MARGIN_NM = 20


def _filter_cutoff_nm(name):
    """Corte do filtro lido do nome, ex.: "Passa Alta 700nm" -> 700. None se
    o nome nao tiver um numero de 3-4 digitos."""
    m = re.search(r'(\d{3,4})\s*nm', name or "", re.I) or re.search(r'\b(\d{3,4})\b', name or "")
    return int(m.group(1)) if m else None


def _is_empty_filter(f):
    return bool(f) and (f.name or "").strip().lower() == "vazio"


def _fluor_key(led, f):
    """Nome do canal de fluorescencia, ex.: LED 365 + filtro de 700nm -> "365_F700"
    (ou "365_P3", pela posicao, se o nome do filtro nao tiver o corte)."""
    cutoff = _filter_cutoff_nm(f.name)
    return f"{led}_F{cutoff}" if cutoff else f"{led}_P{f.index}"


def _fluor_label(entry):
    filt = f"filtro {entry['cutoff_nm']}nm" if entry.get("cutoff_nm") else entry.get("filter_name") or f"posição {entry['filter_index']}"
    return f"{entry['led']}nm → {filt}"


def _routine_fluor_plan(project):
    """Etapas de FLUORESCENCIA da rotina do projeto, ja expandidas (LED "all"
    com filtro vira 8 canais) e sem repeticao (mesmo LED + mesmo filtro so
    uma vez, valendo a primeira). Etapas com filtro Vazio ficam de fora: a
    reflectancia das 8 bandas ja e sempre capturada (etapa 1). Cada item:
    {key, led, filter_index, filter_name, filter_steps, cutoff_nm, exposure_ms}."""
    filters = {f.index: f for f in FilterPosition.objects.filter(project=project)}
    plan, seen = [], set()
    for s in RoutineStep.objects.filter(project=project):
        f = filters.get(s.filter_index)
        if f is None or _is_empty_filter(f):
            continue
        leds = list(LED_BANDS) if s.led == ROUTINE_LED_ALL else [s.led]
        for led in leds:
            if led not in LED_BANDS:
                continue
            key = _fluor_key(led, f)
            if key in seen:
                continue
            seen.add(key)
            plan.append({"key": key, "led": led, "filter_index": f.index, "filter_name": f.name,
                         "filter_steps": f.steps, "cutoff_nm": _filter_cutoff_nm(f.name),
                         "exposure_ms": float(s.exposure_ms or FLUOR_DEFAULT_EXPOSURE_MS)})
    return plan


def _fluor_step_seconds(exposure_ms):
    """Estimativa do tempo de UMA etapa de fluorescencia (escuro + aceso a
    ~10 quadros/s no YUYV, mais abertura da camera) -- so pra barra de
    progresso da tela."""
    _units, n = ArducamCamera.fluor_plan(round(exposure_ms * 10))
    return round(1.5 + (2 * n + 2 * ArducamCamera.FLUOR_DISCARD) * 0.1, 1)


@login_required
@require_unlocked
def param_routine_save(request):
    """Salva a rotina de etapas do projeto ativo, substituindo a anterior
    inteira. Corpo: {"steps": [{"led": "all"|"365"|..., "filter": 1..6,
    "exposure_ms": num (so fluorescencia)}, ...]}, na ordem de execucao.

    A etapa 1 e obrigatoria e fixa: Reflectancia (todos os LEDs) no filtro
    Vazio -- e dela que saem as 8 bandas calibradas que o resto do app usa.
    Como a aquisicao executa a rotina, ela trava junto com o resto da
    parametrizacao (@require_unlocked)."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    try:
        raw_steps = json.loads(request.body or "{}").get("steps") or []
    except (ValueError, AttributeError):
        return JsonResponse({"ok": False, "error": "Dados inválidos."}, status=400)
    filters = {f.index: f for f in FilterPosition.objects.filter(project=project)}
    empty_idx = _empty_filter_index(project)
    valid_leds = {ROUTINE_LED_ALL, *LED_BANDS}
    steps = []
    for i, s in enumerate(raw_steps, start=1):
        s = s or {}
        led = str(s.get("led", ""))
        try:
            filt = int(s.get("filter"))
        except (TypeError, ValueError):
            filt = None
        if led not in valid_leds or filt not in filters:
            return JsonResponse({"ok": False, "error": f"Etapa {i}: LED ou filtro inválido."}, status=400)
        exposure_ms = None
        if not _is_empty_filter(filters[filt]):
            try:
                exposure_ms = float(s.get("exposure_ms") or FLUOR_DEFAULT_EXPOSURE_MS)
            except (TypeError, ValueError):
                return JsonResponse({"ok": False, "error": f"Etapa {i}: exposição inválida."}, status=400)
            if not 1 <= exposure_ms <= FLUOR_MAX_EXPOSURE_MS:
                return JsonResponse({"ok": False,
                    "error": f"Etapa {i}: exposição deve ficar entre 1 e {FLUOR_MAX_EXPOSURE_MS} ms."}, status=400)
        steps.append(RoutineStep(project=project, order=i, led=led, filter_index=filt,
                                 exposure_ms=exposure_ms))
    if not steps or steps[0].led != ROUTINE_LED_ALL or steps[0].filter_index != empty_idx:
        return JsonResponse({"ok": False,
            "error": "A etapa 1 tem que ser Reflectância (todos) no filtro Vazio."}, status=400)
    with transaction.atomic():
        RoutineStep.objects.filter(project=project).delete()
        RoutineStep.objects.bulk_create(steps)
    return JsonResponse({"ok": True, "count": len(steps)})


@login_required
def param_motor(request):
    """Jog do motor por um numero de passos (para posicionar filtros)."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    horario = (request.POST.get('dir') == 'cw')
    steps = max(1, min(int(request.POST.get('steps', 10)), 2000))
    pi = get_pi()
    _prepare_motor_move(pi)
    girar(pi, horario, steps)
    return JsonResponse({"pos": round(_motor_pos, 1), "steps": _pos_steps(),
                         "limit": _limit_triggered(pi)})


@login_required
@require_unlocked
def param_save(request):
    """Salva nome/steps dos 6 filtros e a intensidade das 8 bandas, do
    projeto ativo."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    data = json.loads(request.body or "{}")

    for f in data.get('filters', []):
        try:
            idx = int(f['index'])
        except (KeyError, ValueError, TypeError):
            continue
        name = (f.get('name') or "").strip() or DEFAULT_FILTER_NAME
        try:
            steps = int(f.get('steps') or 0)
        except (ValueError, TypeError):
            steps = 0
        FilterPosition.objects.filter(project=project, index=idx).update(name=name, steps=steps)

    for b in data.get('bands', []):
        nm = b.get('nm')
        try:
            intensity = max(0, min(255, int(b.get('intensity') or 0)))
        except (ValueError, TypeError):
            intensity = 0
        updates = {"intensity": intensity}
        if 'exposure_time_absolute' in b:
            try:
                updates["exposure_time_absolute"] = max(1, min(_max_refl_exposure(project),
                                                               int(b.get('exposure_time_absolute') or 157)))
            except (ValueError, TypeError):
                pass
        bp = BandParameter.objects.filter(project=project, nm=nm).first()
        if bp and any(getattr(bp, k) != v for k, v in updates.items()):
            updates["updated"] = timezone.now()
            BandParameter.objects.filter(pk=bp.pk).update(**updates)

    return JsonResponse({"ok": True})


@login_required
@require_unlocked
def param_camera_save(request):
    """Salva e aplica na camera de verdade os controles V4L2/UVC. Espera JSON
    com os mesmos nomes de campo de CameraSettings; campos omitidos mantem o
    valor salvo anteriormente (permite salvar so um slider por vez)."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    data = json.loads(request.body or "{}")
    cs = _ensure_camera_settings(project)
    before = _camera_settings_v4l2_dict(cs)

    changed = False
    for field in CAMERA_BOOL_FIELDS:
        if field in data:
            value = bool(data[field])
            changed = changed or getattr(cs, field) != value
            setattr(cs, field, value)
    for field in CAMERA_INT_FIELDS:
        if field in data:
            lo, hi = CAMERA_CONTROL_RANGES[field]
            try:
                value = _clamp(int(data[field]), lo, hi)
            except (ValueError, TypeError):
                continue
            changed = changed or getattr(cs, field) != value
            setattr(cs, field, value)
    if changed:
        cs.save()

    # So manda pro driver o que mudou: reenviar tudo a cada slider faz a
    # Arducam renegociar controles (ex.: exposure_dynamic_framerate) com o
    # stream rodando e o USB cai.
    after = _camera_settings_v4l2_dict(cs)
    to_apply = {k: v for k, v in after.items() if before.get(k) != v}
    ok, err = camera.apply_controls(to_apply) if to_apply else (True, "")
    return JsonResponse({"ok": ok, "error": err, "settings": _camera_settings_json(cs)})


@login_required
def param_note_save(request):
    """Salva a observacao da parametrizacao do projeto ativo (uma por projeto).
    Nao altera nenhum parametro, entao nao passa pelo bloqueio de projeto travado."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    project.param_note = (json.loads(request.body or "{}").get('text') or "").strip()
    project.save(update_fields=['param_note'])
    return JsonResponse({"ok": True, "text": project.param_note})


@login_required
@require_unlocked
def param_camera_reset(request):
    """Restaura os controles V4L2/UVC pros valores de fabrica e aplica na camera."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    cs, _created = CameraSettings.objects.update_or_create(project=project, defaults=CAMERA_DEFAULTS)
    ok, err = camera.apply_controls(_camera_settings_full_for_driver(cs))
    return JsonResponse({"ok": ok, "error": err, "settings": _camera_settings_json(cs)})


@login_required
def param_posicionar(request):
    """Vai ao fim de curso (referencia) e depois anda `steps` no sentido inverso
    ao homing, chegando na posicao do filtro."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    steps = min(abs(int(request.POST.get('steps', 0))), MAX_HOME_STEPS)
    pi = get_pi()
    _prepare_motor_move(pi)
    with _motor_lock:
        found = _home_nolock(pi)
        if not found:
            return JsonResponse({"ok": False,
                                 "error": "Fim de curso nao encontrado (verifique o sentido do homing).",
                                 "pos": round(_motor_pos, 1), "steps": _pos_steps(),
                                 "limit": _limit_triggered(pi)}, status=409)
        if steps > 0:
            _girar_nolock(pi, not HOME_DIR_HORARIO, steps)  # sentido inverso ao homing
    return JsonResponse({"ok": True, "pos": round(_motor_pos, 1),
                         "steps": _pos_steps(), "limit": _limit_triggered(pi)})


def _qr_mm_from_content(text):
    """Extrai o tamanho em mm do conteudo do QR (primeiro numero).
    Ex.: '50', '50x50', '50mm' -> 50.0. None se nao achar numero."""
    m = re.search(r'\d+(?:[.,]\d+)?', text or "")
    return float(m.group().replace(',', '.')) if m else None


def _detect_qr(frame):
    """Tenta detectar e decodificar um QR com dois detectores em sequencia --
    QRCodeDetectorAruco primeiro (pipeline baseado em deteccao de ArUco,
    bem mais robusto a angulo/distancia/foco/iluminacao reais que o
    QRCodeDetector classico -- confirmado com QRs sinteticos rotacionados,
    pequenos e desfocados: o classico falha sozinho em varios desses casos
    que o Aruco resolve, e vice-versa em alguns), caindo pro classico se o
    primeiro achar o quadrado mas nao conseguir LER o conteudo (sem
    conteudo nao da pra saber o tamanho em mm, entao so achar os 4 cantos
    nao basta). Se nenhum dos dois decodificar, ainda devolve os PONTOS do
    melhor achado (se algum localizou o quadrado), pra a UI poder desenhar
    onde ele acha que esta o QR mesmo sem ler o texto -- ajuda a diagnosticar
    (achou a posicao mas esta desfocado? nem achou o quadrado?)."""
    best_points = None
    for detector in (cv2.QRCodeDetectorAruco(), cv2.QRCodeDetector()):
        data, points, _ = detector.detectAndDecode(frame)
        if points is not None and best_points is None:
            best_points = points
        if points is not None and data:
            return data, points
    return "", best_points


def _qr_debug_payload(frame, points=None):
    """Frame capturado (PNG base64) + pontos (se algum detector achou o
    quadrado do QR, mesmo sem ler o conteudo) -- devolvido em TODA falha de
    param_geo_frame, pra dar pro usuario/UI algo visual pra diagnosticar em
    vez de so um texto de erro (estava escuro? o QR nem apareceu no quadro?
    ta desfocado?)."""
    ok_enc, buf = cv2.imencode('.png', frame)
    image_data = f"data:image/png;base64,{base64.b64encode(buf.tobytes()).decode('ascii')}" if ok_enc else ""
    payload = {"image_data": image_data, "width": int(frame.shape[1]), "height": int(frame.shape[0])}
    if points is not None:
        pts = np.array(points, dtype=float).reshape(-1, 2)
        payload["points"] = [[round(x, 1), round(y, 1)] for x, y in pts.tolist()]
    return payload


@login_required
@require_unlocked
def param_geo_frame(request):
    """Acende um LED (GEO_CAL_LED_NM por padrao, ou a banda escolhida no POST
    -- a caixa e fechada/escura, sem isso o QR nao aparece exposto o
    suficiente), captura um frame EM EXPOSICAO AUTOMATICA (ver
    capture_stabilized_auto -- mais robusto pra enxergar o QR do que
    depender de um tempo manual mal ajustado), detecta o QR (tamanho no
    conteudo) e calcula mm/pixel. Bandas diferentes iluminam um QR impresso
    de jeitos bem diferentes (LED/sensor mais ou menos eficiente naquele
    comprimento de onda) -- deixar escolher permite testar qual enxerga
    melhor na bancada de cada um, sem precisar mudar codigo."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    if not _stop_active_stream():
        return JsonResponse({"ok": False,
            "error": "O stream anterior ainda está encerrando, tente de novo."}, status=503)

    nm = request.POST.get('band') or GEO_CAL_LED_NM
    if nm not in LED_BANDS:
        nm = GEO_CAL_LED_NM

    pi = get_pi()
    _use_capture_mode(project)
    try:
        _goto_filter(pi, _empty_filter(project), home=True)   # QR fotografado sem filtro
    except FilterMoveError as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=409)
    pin = LED_BANDS[nm]
    bp = _band_capture_params(project).get(nm)
    _cancel_led_off(nm)
    for other_pin in LED_BANDS.values():
        _led_set(pi, other_pin, 0)
    frame = None
    try:
        _led_set(pi, pin, bp.intensity if bp else BAND_DEFAULT_INTENSITY)
        # Era exposicao AUTOMATICA com 8 s de LED aceso (tempo pro automatico
        # convergir) -- passava do limite LED_MAX_ON_SECONDS. Agora usa a
        # exposicao manual da banda (a mesma das capturas, ajustada pelo PTFE),
        # com a estabilizacao normal de 3 s. Se o QR nao for detectado, a
        # mensagem de erro sugere ajustar a exposicao.
        frame = camera.capture_stabilized(LED_STABILIZE_SECONDS,
                                          exposure=_capture_exposure(_ensure_camera_settings(project), bp))
    finally:
        _led_set(pi, pin, 0)
        camera.release()
    if frame is None:
        return JsonResponse({"ok": False, "error": "Sem imagem da câmera."}, status=409)

    data, points = _detect_qr(frame)
    if points is None:
        return JsonResponse({"ok": False, "band": nm,
                             "error": "Nenhum QR detectado no frame — confira se ele está visível, "
                                      "focado e iluminado na imagem abaixo. Se estiver escuro ou estourado, "
                                      "ajuste a exposição dessa banda (Iluminação) ou escolha outra banda.",
                             **_qr_debug_payload(frame)}, status=422)

    qr_mm = _qr_mm_from_content(data)
    if qr_mm is None or qr_mm <= 0:
        error = (f"QR localizado, mas não deu pra ler o conteúdo ('{data}'). "
                 f"Codifique o lado em mm (ex.: '50')." if data else
                 "QR localizado (achei o quadrado), mas não consegui ler o conteúdo — "
                 "pode estar desfocado, pequeno ou com reflexo. Veja a imagem abaixo e reposicione.")
        return JsonResponse({"ok": False, "band": nm, "error": error,
                             **_qr_debug_payload(frame, points)}, status=422)

    pts = np.array(points, dtype=float).reshape(-1, 2)   # 4 cantos
    sides = [float(np.linalg.norm(pts[i] - pts[(i + 1) % 4])) for i in range(4)]
    avg_px = sum(sides) / len(sides)
    deviation = (max(sides) - min(sides)) / avg_px if avg_px else 1.0
    mm_per_pixel = qr_mm / avg_px
    px_per_mm = avg_px / qr_mm

    ok_enc, buf = cv2.imencode('.png', frame)   # frame -> PNG em memoria
    qr_points = [[round(x, 1), round(y, 1)] for x, y in pts.tolist()]

    # uma calibracao espacial por projeto -- a nova SUBSTITUI a anterior
    # (nao acumula linha no banco a cada captura, ver models.py)
    cal, _created = GeometricCalibration.objects.update_or_create(
        project=project,
        defaults={"mm_per_pixel": mm_per_pixel, "px_per_mm": px_per_mm, "qr_mm": qr_mm,
                  "qr_px": avg_px, "qr_content": (data or "")[:200], "deviation": deviation,
                  "qr_points": qr_points})
    if ok_enc:
        if cal.image:
            cal.image.delete(save=False)   # apaga o arquivo antigo do disco, senao fica orfao
        cal.image.save(f"{_dated_name(project, 'geometrica')}.png", ContentFile(buf.tobytes()), save=False)
    cal.save()

    return JsonResponse({
        "ok": True,
        "band": nm,
        "mm_per_pixel": round(mm_per_pixel, 6),
        "px_per_mm": round(px_per_mm, 4),
        "qr_mm": qr_mm,
        "qr_px": round(avg_px, 1),
        "deviation_pct": round(deviation * 100, 1),
        "content": data,
        "tilted": deviation > 0.05,   # >5% de divergencia entre os lados = torto
        "image_url": cal.image.url if cal.image else "",
        "points": qr_points,   # 4 cantos do QR (pixels da imagem) -- pra desenhar o quadrilatero na UI
        "width": int(frame.shape[1]), "height": int(frame.shape[0]),
    })


@login_required
@require_unlocked
def param_reflectance_capture(request):
    """Tira uma foto por banda (LED_BANDS, brilho cheio) e guarda os frames em
    memoria (processo do Django). Retorna a foto da banda REFL_BASE_BAND (como
    data URL) para o usuario desenhar a bounding box da referencia 100%.

    Tambem salva uma copia de cada banda em
    projects/reflectance_parametrization/<timestamp>-<projeto>-reflectancia100/,
    so pra conferirmos as fotos tiradas (modo de teste)."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    # Encerra qualquer stream MJPEG ativo: a camera UVC so aceita um leitor
    # por vez e, com o stream aberto, a captura pode travar ou entregar frames
    # invalidos. O botao na pagina ja para o stream; aqui e so a rede de seguranca.
    if not _stop_active_stream():
        return JsonResponse({"ok": False,
            "error": "O stream anterior ainda está encerrando, tente de novo."}, status=503)

    pi = get_pi()
    _use_capture_mode(project)
    # o branco de referencia e da REFLECTANCIA: sempre sem filtro (Vazio),
    # independente de onde a roda ficou (ex.: "Posicionar" num teste)
    try:
        _goto_filter(pi, _empty_filter(project), home=True)
    except FilterMoveError as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=409)
    bparams = _band_capture_params(project)
    cam = _ensure_camera_settings(project)
    for nm in LED_BANDS:
        _cancel_led_off(nm)  # evita apagar a banda no meio da exposicao
    for pin in LED_BANDS.values():
        _led_set(pi, pin, 0)

    frames = {}
    base_frame = None
    try:
        for nm, pin in LED_BANDS.items():
            bp = bparams.get(nm)
            _led_set(pi, pin, bp.intensity if bp else BAND_DEFAULT_INTENSITY)
            # le frames de verdade (descartando) durante a estabilizacao, em
            # vez de dormir com a camera fechada -- e o que deixa o
            # auto-exposure convergir de fato (ver capture_stabilized). Exposicao
            # manual e por banda (BandParameter.exposure_time_absolute), a nao
            # ser que o toggle "automatica" (card Iluminacao) esteja ligado --
            # bandas com LED/sensor mais fraco ou mais forte raramente cabem
            # numa exposicao unica.
            frame = camera.capture_stabilized(LED_STABILIZE_SECONDS,
                exposure=_capture_exposure(cam, bp))
            _led_set(pi, pin, 0)
            time.sleep(1.5)  # espera o LED apagar antes da proxima banda
            if frame is None:
                return JsonResponse({"ok": False,
                    "error": f"Sem imagem da câmera (banda {nm}nm)."}, status=409)
            frames[nm] = frame
            if nm == REFL_BASE_BAND:
                base_frame = frame
    finally:
        for pin in LED_BANDS.values():
            _led_set(pi, pin, 0)
        camera.release()

    # copia de teste: 1 PNG por banda, mesmo nome/timestamp da captura
    folder = _dated_name(project, "reflectancia100")
    out_dir = os.path.join(settings.MEDIA_ROOT, "reflectance_parametrization", folder)
    os.makedirs(out_dir, exist_ok=True)
    for nm, frame in frames.items():
        cv2.imwrite(os.path.join(out_dir, f"{nm}nm.png"), frame)
    print(f"Captura de reflectancia salva em: {out_dir}")

    # colorido SO na exibicao -- o bbox e arrastado sobre essa imagem, mas a
    # media de verdade (param_reflectance_compute) le de _reflectance_capture,
    # os frames crus guardados em memoria logo abaixo, nunca essa versao
    image_data = _encode_png_b64(base_frame, colorize=True)
    if image_data is None:
        return JsonResponse({"ok": False, "error": "Falha ao codificar imagem."}, status=500)

    session = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    with _reflectance_lock:
        _reflectance_capture.clear()
        _reflectance_capture['session'] = session
        _reflectance_capture['frames'] = frames
        _reflectance_capture['folder'] = folder   # fotos inteiras -> ReflectanceCalibration.frames_dir

    return JsonResponse({"ok": True, "session": session, "folder": folder,
                         "image_data": image_data,
                         "width": int(base_frame.shape[1]), "height": int(base_frame.shape[0])})


@login_required
@require_unlocked
def param_reflectance_compute(request):
    """Recebe a bbox (pixels, na imagem da banda REFL_BASE_BAND) escolhida pelo
    usuario; calcula a media de cada banda dentro dela e salva a calibracao."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    data = json.loads(request.body or "{}")

    with _reflectance_lock:
        session = _reflectance_capture.get('session')
        frames = _reflectance_capture.get('frames')
        frames_dir = _reflectance_capture.get('folder', "")

    if not frames or data.get('session') != session:
        return JsonResponse({"ok": False,
            "error": "Sessão de captura expirada — tire as fotos de novo."}, status=409)

    try:
        x = max(0, int(data['x'])); y = max(0, int(data['y']))
        w = max(1, int(data['w'])); h = max(1, int(data['h']))
    except (KeyError, ValueError, TypeError):
        return JsonResponse({"ok": False, "error": "Bounding box inválida."}, status=400)

    means, sat_pct = {}, {}
    for nm, frame in frames.items():
        fh, fw = frame.shape[:2]
        x0, y0 = min(x, fw - 1), min(y, fh - 1)
        x1, y1 = min(x + w, fw), min(y + h, fh)
        crop = frame[y0:y1, x0:x1]
        means[nm] = round(float(crop.mean()), 2) if crop.size else 0.0
        gray = crop if crop.ndim == 2 else cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        sat_pct[nm] = round(float((gray >= SATURATION_RAW_THRESHOLD).mean() * 100), 1) if crop.size else 0.0

    # uma calibracao de reflectancia 100% por projeto -- a nova SUBSTITUI a
    # anterior (nao acumula linha no banco a cada captura/recalculo de bbox)
    cal, _created = ReflectanceCalibration.objects.update_or_create(
        project=project, defaults={"means": means, "bbox_x": x, "bbox_y": y, "bbox_w": w, "bbox_h": h,
                                   "frames_dir": frames_dir})
    base_frame = frames.get(REFL_BASE_BAND)
    if base_frame is not None:
        ok_enc, buf = cv2.imencode('.png', base_frame)
        if ok_enc:
            if cal.image:
                cal.image.delete(save=False)
            cal.image.save(f"{_dated_name(project, 'reflectancia100')}.png", ContentFile(buf.tobytes()), save=False)
    cal.save()

    # Mantem a sessao/frames vivos: o usuario pode arrastar de novo pra ajustar
    # a bbox e recalcular quantas vezes quiser sobre as MESMAS fotos. So e
    # substituida quando uma nova captura acontecer (param_reflectance_capture).

    return JsonResponse({"ok": True, "means": means, "warnings": _white_warnings(means, sat_pct)})


def _white_warnings(means, sat_pct=None):
    """Bandas em que o branco (PTFE) esta estourado ou perto disso:
    [{"nm", "level", "pct_scale", "sat_pct"}]. Com o branco no teto, a
    reflectancia das amostras sai superestimada -- baixar exposicao/LED."""
    out = []
    for nm, v in (means or {}).items():
        sp = (sat_pct or {}).get(nm, 0.0)
        if v is not None and (v >= WHITE_HIGH_RAW or sp >= 1.0):
            out.append({"nm": nm, "level": round(v), "pct_scale": round(100 * v / SENSOR_CEILING_RAW),
                        "sat_pct": sp})
    return out


@login_required
@require_unlocked
def param_band_ptfe_expose(request):
    """Ajuste automatico da exposicao de cada banda olhando o PTFE: com a placa
    na frente da camera (roda no Vazio), acende cada banda na intensidade
    configurada e procura a exposicao em que o p95 da imagem (= parte mais
    clara da placa) fica em ~PTFE_TARGET_RAW -- alto, mas longe do teto da
    camera (SENSOR_CEILING_RAW). Resposta do sensor e linear acima do nivel de
    preto, entao cada passo corrige proporcionalmente; estourado, divide por 3.
    NAO salva: devolve os valores pra tela preencher os campos de cada banda
    (o usuario confere e salva). A intensidade do LED nunca e mexida (se nem a maior
    exposicao chega no alvo, avisa pra subir o LED; se nem a menor fica abaixo
    do teto, avisa pra baixar)."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    if not _stop_active_stream():
        return JsonResponse({"ok": False,
            "error": "O stream anterior ainda está encerrando, tente de novo."}, status=503)
    pi = get_pi()
    _use_capture_mode(project)
    try:
        _goto_filter(pi, _empty_filter(project), home=True)
    except FilterMoveError as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=409)
    top = _max_refl_exposure(project) if _is_yuyv(project) else min(_max_refl_exposure(project),
                                                                     PTFE_MJPG_MAX_EXPOSURE)
    bparams = _band_capture_params(project)
    for nm in LED_BANDS:
        _cancel_led_off(nm)
    for pin in LED_BANDS.values():
        _led_set(pi, pin, 0)

    def level(frame):
        g = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        return float(np.percentile(g, PTFE_METRIC_PERCENTILE))

    results = {}
    try:
        dark_frame = camera.capture_stabilized(1.0, exposure=100)
        dark = float(np.median(dark_frame if dark_frame.ndim == 2 else
                               cv2.cvtColor(dark_frame, cv2.COLOR_BGR2GRAY))) if dark_frame is not None else 22.0
        for nm, pin in LED_BANDS.items():
            bp = bparams.get(nm)
            intensity = bp.intensity if bp else BAND_DEFAULT_INTENSITY
            if not intensity:
                results[nm] = {"status": "led_off"}
                continue
            e = max(1, min(top, PTFE_START_MAX_EXPOSURE, bp.exposure_time_absolute if bp else 157))
            _led_set(pi, pin, intensity)
            history, warm = [], LED_STABILIZE_SECONDS
            band_t0 = time.monotonic()
            for _ in range(PTFE_MAX_ITERATIONS):
                if time.monotonic() - band_t0 > PTFE_BAND_MAX_SECONDS:
                    break   # limite de tempo da banda: fica com a melhor medida ate aqui
                if _led_on_seconds(pin) + PTFE_SETTLE_SECONDS + 0.3 > PTFE_LED_BUDGET_SECONDS:
                    # nao cabe mais uma foto nesse ciclo: apaga, descansa e
                    # reacende (com a estabilizacao inteira de novo)
                    _led_set(pi, pin, 0)
                    time.sleep(PTFE_LED_REST_SECONDS)
                    _led_set(pi, pin, intensity)
                    warm = LED_STABILIZE_SECONDS
                frame = camera.capture_stabilized(warm, exposure=e)
                warm = PTFE_SETTLE_SECONDS
                if frame is None:
                    break
                m = level(frame)
                history.append((e, m))
                if m < SATURATION_RAW_THRESHOLD and abs(m - PTFE_TARGET_RAW) <= PTFE_TOLERANCE_RAW:
                    break
                if m >= SATURATION_RAW_THRESHOLD:
                    new = max(1, e // 3)
                else:
                    new = round(e * (PTFE_TARGET_RAW - dark) / max(m - dark, 1.0))
                    new = max(1, min(top, new))
                if new == e:
                    break   # preso no limite (1 ou top)
                e = new
            _led_set(pi, pin, 0)
            ok_hist = [(ee, mm) for ee, mm in history if mm < SATURATION_RAW_THRESHOLD]
            if not history:
                results[nm] = {"status": "camera"}
            elif not ok_hist:
                results[nm] = {"status": "min", "exposure": 1, "level": round(history[-1][1])}
            else:
                ee, mm = min(ok_hist, key=lambda t: abs(t[1] - PTFE_TARGET_RAW))
                status = "ok" if abs(mm - PTFE_TARGET_RAW) <= 2 * PTFE_TOLERANCE_RAW else (
                    "max" if mm < PTFE_TARGET_RAW and ee >= top else "approx")
                results[nm] = {"status": status, "exposure": ee, "level": round(mm)}
    finally:
        for pin in LED_BANDS.values():
            _led_set(pi, pin, 0)
        camera.release()

    for r in results.values():
        if "exposure" in r:
            r["exposure_ms"] = exposure_units_to_ms_str(r["exposure"])
    return JsonResponse({"ok": True, "results": results, "target": PTFE_TARGET_RAW,
                         "dark": round(dark, 1)})


@login_required
@require_unlocked
def param_refl_mode(request):
    """Modo de calibração da reflectância do projeto ativo: "mean" (média da
    região, um branco/escuro por banda) ou "pixel" (pixel a pixel, fotos
    inteiras da calibração -- exige frames_dir nas duas calibrações)."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    mode = (json.loads(request.body or "{}")).get("mode")
    if mode not in Project.ReflectanceMode.values:
        return JsonResponse({"ok": False, "error": "Modo inválido."}, status=400)
    if mode == Project.ReflectanceMode.PIXEL:
        refl = ReflectanceCalibration.objects.filter(project=project).first()
        refl0 = ReflectanceZeroCalibration.objects.filter(project=project).first()
        if not _pixel_cal_ok(refl, refl0):
            return JsonResponse({"ok": False, "error": "O modo pixel a pixel usa as fotos inteiras da calibração, "
                                 "que só ficam guardadas em calibrações feitas a partir desta versão. "
                                 "Refaça as calibrações 100% e 0% e tente de novo."}, status=409)
    project.refl_mode = mode
    project.save(update_fields=["refl_mode"])
    return JsonResponse({"ok": True, "mode": mode})


@login_required
@require_unlocked
def param_reflectance_zero(request):
    """Referencia escura (0%): 1 foto por banda, LEDs sempre apagados, mas
    cada foto tirada sob a MESMA exposicao manual configurada pra essa banda
    (BandParameter.exposure_time_absolute) -- ruido/corrente de escuro do
    sensor varia com o tempo de exposicao, entao com exposicao diferente por
    banda o 0% tambem precisa ser por banda (senao a formula
    (raw-dark)/(white-dark) fica inconsistente pras bandas com exposicao
    diferente da usada no 0% antigo, unico pra todas).

    Tambem salva uma copia de cada banda em
    projects/reflectance_parametrization/<timestamp>-<projeto>-reflectancia0/,
    igual a calibracao de 100%."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    if not _stop_active_stream():
        return JsonResponse({"ok": False,
            "error": "O stream anterior ainda está encerrando, tente de novo."}, status=503)

    pi = get_pi()
    _use_capture_mode(project)   # escuro no MESMO formato/exposicao real da medida
    bparams = _band_capture_params(project)
    cam = _ensure_camera_settings(project)
    for nm in LED_BANDS:
        _cancel_led_off(nm)
    for pin in LED_BANDS.values():
        _led_set(pi, pin, 0)  # LEDs ficam apagados o tempo todo (referencia escura)

    frames = {}
    try:
        for nm in LED_BANDS:
            bp = bparams.get(nm)
            frame = camera.capture_stabilized(LED_STABILIZE_SECONDS,
                exposure=_capture_exposure(cam, bp))
            if frame is None:
                return JsonResponse({"ok": False,
                    "error": f"Sem imagem da câmera (banda {nm}nm)."}, status=409)
            frames[nm] = frame
    finally:
        camera.release()

    means = {nm: round(float(frame.mean()), 2) for nm, frame in frames.items()}

    # copia de teste: 1 PNG por banda, mesmo nome/timestamp da captura
    folder = _dated_name(project, "reflectancia0")
    out_dir = os.path.join(settings.MEDIA_ROOT, "reflectance_parametrization", folder)
    os.makedirs(out_dir, exist_ok=True)
    for nm, frame in frames.items():
        cv2.imwrite(os.path.join(out_dir, f"{nm}nm.png"), frame)
    print(f"Captura de reflectancia 0% salva em: {out_dir}")

    # uma calibracao de reflectancia 0% por projeto -- a nova SUBSTITUI a anterior
    cal, _created = ReflectanceZeroCalibration.objects.update_or_create(
        project=project, defaults={"means": means, "frames_dir": folder})
    base_frame = frames.get(REFL_BASE_BAND)
    image_data = ""
    if base_frame is not None:
        ok_enc, buf = cv2.imencode('.png', base_frame)  # cru -- e o que vai pro disco (cal.image)
        if ok_enc:
            if cal.image:
                cal.image.delete(save=False)
            cal.image.save(f"{_dated_name(project, 'reflectancia0')}.png", ContentFile(buf.tobytes()), save=False)
        # colorido SO na resposta JSON (exibicao) -- encode separado do que foi salvo em disco
        image_data = _encode_png_b64(base_frame, colorize=True) or ""
    cal.save()

    return JsonResponse({"ok": True, "means": means, "image_data": image_data,
                         "width": int(base_frame.shape[1]) if base_frame is not None else 0,
                         "height": int(base_frame.shape[0]) if base_frame is not None else 0})


@login_required
@require_unlocked
def param_band_auto_expose(request):
    """Acende cada banda (no brilho ja configurado), deixa a exposicao
    automatica da camera convergir pra ela e SALVA o valor que a camera
    escolheu como o tempo de exposicao MANUAL dessa banda -- assim descobre o
    tempo ideal de cada uma sem chute manual, mas fica fixo/reproduzivel nas
    capturas de verdade dai em diante (ver _capture_exposure). Tambem desliga
    o toggle "exposicao automatica" do projeto, senao os valores recem-salvos
    seriam ignorados na proxima captura."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    # Desativado em 2026-12-07: deixava cada LED 8 s aceso (passa de
    # LED_MAX_ON_SECONDS) e nao tinha mais botao na tela -- substituido pelo
    # "Ajustar exposicao pelo PTFE" (param_band_ptfe_expose).
    return JsonResponse({"ok": False, "error": "Substituído pelo botão \"Ajustar exposição pelo PTFE\"."},
                        status=410)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    if not _stop_active_stream():
        return JsonResponse({"ok": False,
            "error": "O stream anterior ainda está encerrando, tente de novo."}, status=503)

    pi = get_pi()
    bparams = _band_capture_params(project)
    for nm in LED_BANDS:
        _cancel_led_off(nm)
    for pin in LED_BANDS.values():
        _led_set(pi, pin, 0)

    exposures = {}
    failed = []
    try:
        for nm, pin in LED_BANDS.items():
            bp = bparams.get(nm)
            _led_set(pi, pin, bp.intensity if bp else BAND_DEFAULT_INTENSITY)
            frame, exposure = camera.capture_stabilized_auto(BAND_AUTO_EXPOSE_SECONDS)
            _led_set(pi, pin, 0)
            time.sleep(1.5)  # espera o LED apagar antes da proxima banda
            if frame is not None and exposure is not None:
                exposures[nm] = exposure
            else:
                failed.append(nm)
    finally:
        for pin in LED_BANDS.values():
            _led_set(pi, pin, 0)
        camera.release()

    for nm, exposure in exposures.items():
        BandParameter.objects.filter(project=project, nm=nm).update(
            exposure_time_absolute=exposure, updated=timezone.now())
    if exposures:
        _ensure_camera_settings(project)
        CameraSettings.objects.filter(project=project).update(auto_exposure=False, updated=timezone.now())

    return JsonResponse({"ok": True, "exposures": exposures, "failed": failed})


# ─────────────────────────────────────────────────────────────
# Data Acquisition
# ─────────────────────────────────────────────────────────────
@login_required
@require_project
@require_calibrations
def data_acquisition(request):
    project = _get_active_project(request)
    # se ainda nao existe NENHUMA aquisicao, salvar essa vai travar o projeto
    # (ver _project_locked) -- a tela avisa com um modal antes de confirmar
    is_first_acquisition = not DataAcquisition.objects.filter(project=project).exists()
    acq = DataAcquisition.objects.filter(project=project).first()   # aquisicao mais recente DESSE projeto
    bands = [{"nm": nm, "color": LED_COLORS[nm]} for nm in LED_BANDS]
    acq_images = []
    rgb_url = ""
    if acq and acq.folder:
        for nm in LED_BANDS:
            raw_url = f"{settings.MEDIA_URL}acquisitions/{acq.folder}/raw/{nm}nm.png"
            # normalizada so existe pras bandas que tinham calibracao valida
            # no momento do salvamento -- confere o arquivo de verdade em
            # disco, nao um campo no banco (DataAcquisition nao guarda mais
            # means/reflectance do frame inteiro)
            norm_url = (f"{settings.MEDIA_URL}acquisitions/{acq.folder}/{_acquisition_calibrated_subdir(acq)}/{nm}nm.png"
                        if _acquisition_has_calibrated(acq, nm) else "")
            # banda unica -> exibe com o colormap nipy_spectral (ver _spectral_url);
            # o arquivo em disco continua cru, so a URL de exibicao muda
            # ?thumb=1 -> miniatura JPEG reduzida (ver band_image_colored)
            acq_images.append({"nm": nm, "raw_url": _spectral_url(raw_url) + "?thumb=1",
                               "norm_url": _spectral_url(norm_url) + "?thumb=1" if norm_url else ""})
        rgb_path = os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder, "rgb.png")
        if os.path.exists(rgb_path):
            rgb_url = f"{settings.MEDIA_URL}acquisitions/{acq.folder}/rgb.png"
    # etapas de fluorescencia da rotina -- so pra barra de progresso estimar
    # o tempo (e mostrar o nome da etapa em andamento)
    fluor_steps = [{"label": _fluor_label(e), "seconds": _fluor_step_seconds(e["exposure_ms"])}
                   for e in _routine_fluor_plan(project)]
    return render(request, "pages/data_acquisition.html",
                  {"acq": acq, "bands": bands, "acq_images": acq_images, "project": project,
                   "led_stabilize_seconds": LED_STABILIZE_SECONDS, "rgb_url": rgb_url,
                   "is_first_acquisition": is_first_acquisition,
                   "fluor_steps": fluor_steps, "acq_fluor": _acquisition_fluor_thumbs(acq)})


# ── Colormap "nipy_spectral" (matplotlib) pra exibir bandas unicas ────────
# SO PRA EXIBICAO -- nunca aplicado no arquivo salvo em disco (raw/
# normalized), que precisa continuar em escala de cinza de verdade pra
# roi_measurement_compute (le com cv2.imread(..., IMREAD_GRAYSCALE)) e
# qualquer outra conta calcularem a intensidade certa. O composto RGB
# (_rgb_composite) tambem nunca passa por aqui -- ja e uma imagem colorida
# de verdade (3 bandas -> R/G/B), nao uma banda unica pra colorir.
_SPECTRAL_LUT = None


def _spectral_lut():
    """LUT (256x1x3, BGR uint8) do colormap 'nipy_spectral' do matplotlib --
    construida uma vez e cacheada em memoria, aplicada via cv2.LUT."""
    global _SPECTRAL_LUT
    if _SPECTRAL_LUT is None:
        import matplotlib
        cmap = matplotlib.colormaps['nipy_spectral']
        rgb = (np.array([cmap(i / 255.0)[:3] for i in range(256)]) * 255).astype(np.uint8)
        _SPECTRAL_LUT = rgb[:, ::-1].reshape(256, 1, 3)  # RGB -> BGR (convencao do opencv)
    return _SPECTRAL_LUT


def _apply_spectral_cmap(gray):
    """Aplica o colormap 'nipy_spectral' numa imagem em escala de cinza (2D, ou
    3D com os 3 canais iguais -- caso comum aqui, ja que a camera e
    monocromatica mas os frames sao lidos/salvos como BGR). Devolve BGR
    uint8 colorido, pronto pra cv2.imencode."""
    if gray.ndim == 3:
        gray = cv2.cvtColor(gray, cv2.COLOR_BGR2GRAY)
    bgr = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    return cv2.LUT(bgr, _spectral_lut())


def _encode_png_b64(frame, colorize=False):
    """PNG -> data URI base64, pronta pra por num <img src>. colorize=True
    aplica o colormap nipy_spectral ANTES de codificar -- so usar quando esse
    frame especifico nao for tambem salvo em disco por essa mesma chamada
    (ver comentario grande acima). None se o encode falhar."""
    img = _apply_spectral_cmap(frame) if colorize else frame
    ok, buf = cv2.imencode('.png', img)
    if not ok:
        return None
    return f"data:image/png;base64,{base64.b64encode(buf.tobytes()).decode('ascii')}"


# Miniaturas da galeria (Data Acquisition) -- SO EXIBICAO. As thumbs aparecem
# com ~150-350px de largura na tela, entao mandar o PNG cheio (1280x800,
# ~1MB cada, 16 por pagina) so saturava o Wi-Fi e a CPU do Pi, e o stream da
# camera ficava esperando na fila do browser ate tudo terminar. JPEG reduzido
# fica ~70KB e sai ~2.5x mais rapido no Pi. Nunca usado pra nada que va pra
# disco ou pra conta (ROI, calibracao) -- esses continuam lendo os PNG crus.
THUMB_MAX_WIDTH = 640
THUMB_JPEG_QUALITY = 85


def _encode_thumb_jpeg(frame, colorize=False, max_width=THUMB_MAX_WIDTH):
    """Reduz (se maior que max_width) e codifica em JPEG. colorize=True aplica
    o nipy_spectral antes. Devolve bytes ou None se o encode falhar."""
    img = _apply_spectral_cmap(frame) if colorize else frame
    if max_width and img.shape[1] > max_width:
        scale = max_width / img.shape[1]
        img = cv2.resize(img, (max_width, round(img.shape[0] * scale)),
                         interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, THUMB_JPEG_QUALITY])
    return buf.tobytes() if ok else None


def _encode_thumb_b64(frame, colorize=False, max_width=THUMB_MAX_WIDTH):
    """Igual _encode_thumb_jpeg, mas como data URI pra <img src>."""
    data = _encode_thumb_jpeg(frame, colorize, max_width)
    if data is None:
        return None
    return f"data:image/jpeg;base64,{base64.b64encode(data).decode('ascii')}"


SPECTRAL_VIEW_PREFIX = "/spectral-view/"


def _spectral_url(media_url_path):
    """Converte uma URL de midia normal (MEDIA_URL + caminho) na URL
    equivalente servida com o colormap nipy_spectral aplicado (ver view
    band_image_colored) -- string vazia se a entrada for vazia/None."""
    if not media_url_path:
        return ""
    if media_url_path.startswith(settings.MEDIA_URL):
        return SPECTRAL_VIEW_PREFIX + media_url_path[len(settings.MEDIA_URL):]
    return media_url_path  # fallback -- nao deveria acontecer


@login_required
def band_image_colored(request, subpath):
    """Serve qualquer PNG dentro de MEDIA_ROOT com o colormap nipy_spectral
    aplicado -- SO pra exibicao, o arquivo em disco nunca e tocado (ver
    _apply_spectral_cmap). Usado pelas imagens de banda unica (Data
    Acquisition, Annotate, preview de calibracao de reflectancia) -- NAO
    pelo composto RGB nem pela foto do QR da calibracao espacial, que
    continuam servidas direto pelo MEDIA_URL normal (ver _spectral_url).

    `?thumb=1` -> miniatura JPEG reduzida (ver _encode_thumb_jpeg), usada pela
    galeria do Data Acquisition. Sem o parametro, PNG cheio como antes.
    Responde 304 se o browser ja tiver a versao atual (Last-Modified = mtime
    do arquivo), pra recarregar a pagina nao reprocessar tudo de novo."""
    media_root = os.path.normpath(settings.MEDIA_ROOT)
    full_path = os.path.normpath(os.path.join(media_root, subpath))
    if not (full_path == media_root or full_path.startswith(media_root + os.sep)):
        raise Http404()  # tentativa de sair de MEDIA_ROOT (ex.: ../../)
    if not os.path.exists(full_path):
        raise Http404()
    mtime = os.path.getmtime(full_path)
    last_modified = http_date(mtime)
    if not was_modified_since(request.META.get("HTTP_IF_MODIFIED_SINCE"), int(mtime)):
        resp = HttpResponseNotModified()
        resp["Last-Modified"] = last_modified
        return resp
    gray = cv2.imread(full_path, cv2.IMREAD_GRAYSCALE)
    if gray is None:
        raise Http404()
    if request.GET.get("thumb"):
        data = _encode_thumb_jpeg(gray, colorize=True)
        if data is None:
            raise Http404()
        resp = HttpResponse(data, content_type='image/jpeg')
    else:
        colored = _apply_spectral_cmap(gray)
        ok, buf = cv2.imencode('.png', colored)
        if not ok:
            raise Http404()
        resp = HttpResponse(buf.tobytes(), content_type='image/png')
    resp["Last-Modified"] = last_modified
    resp["Cache-Control"] = "private, no-cache"  # sempre revalida (304 barato) -- o arquivo pode ser regravado
    return resp


def _normalize_frame(frame, white_mean, dark_mean):
    """So pra EXIBICAO: reescala o frame (BGR uint8) linearmente usando a
    referencia dessa banda -- dark_mean vira 0, white_mean vira 255. A foto
    crua salva em disco nunca passa por isso. None tambem quando a faixa
    (branco-escuro) e curta demais pra confiar (ver MIN_REFLECTANCE_RANGE) --
    um denominador pequeno amplifica ruido do sensor em vez de mostrar a
    cena de verdade."""
    if white_mean is None or (white_mean - dark_mean) < MIN_REFLECTANCE_RANGE:
        return None
    scaled = (frame.astype(np.float32) - dark_mean) / (white_mean - dark_mean) * 255.0
    return np.clip(scaled, 0, 255).astype(np.uint8)


# ── Calibracao pixel a pixel (Project.refl_mode = "pixel") ────────────────────
# Em vez de UM branco/escuro por banda (media da regiao selecionada), cada pixel
# e comparado com o branco/escuro NAQUELE ponto, usando as fotos inteiras da
# calibracao (frames_dir). Corrige iluminacao desigual -- manchas dos LEDs,
# vinheta da lente. Exige que a placa branca cubra toda a area analisada.
# As fotos de referencia passam por um blur leve: sem ele, o ruido do sensor
# em cada pixel do branco/escuro (desvio ~2 niveis no escuro) passaria pra
# todas as medicoes; a iluminacao varia devagar, entao o blur nao perde nada.
REFL_PIXEL_BLUR_SIGMA = 2.0
# Fora da placa branca nao ha referencia: o "branco" ali e o fundo escuro, e
# dividir por ele inventaria reflectancias absurdas. Pixel com o branco abaixo
# dessa fracao da mediana do branco na regiao selecionada (bbox) fica sem valor (NaN).
REFL_PIXEL_MIN_WHITE_FRAC = 0.5
_pixel_cal_cache = {}            # {chave da calibracao: {nm: (escuro, branco-escuro)}} -- 1 projeto por vez
_pixel_cal_lock = threading.Lock()


def _pixel_mode(project):
    return bool(project) and project.refl_mode == Project.ReflectanceMode.PIXEL


def _pixel_calibration(refl, refl0):
    """{nm: (escuro, branco-escuro)} -- mapas float32 (H, W) das fotos inteiras
    da calibracao. Pixel com faixa branco-escuro curta demais
    (MIN_REFLECTANCE_RANGE) ou branco saturado vira NaN (sem reflectancia
    confiavel ali). None se as fotos nao existem (calibracao antiga, sem frames_dir)."""
    if not (refl and refl0 and refl.frames_dir and refl0.frames_dir):
        return None
    key = (refl.id, refl.frames_dir, str(refl.created), refl0.id, refl0.frames_dir, str(refl0.created))
    with _pixel_cal_lock:
        if key in _pixel_cal_cache:
            return _pixel_cal_cache[key]
    base = os.path.join(settings.MEDIA_ROOT, "reflectance_parametrization")
    maps = {}
    for nm in LED_BANDS:
        white = cv2.imread(os.path.join(base, refl.frames_dir, f"{nm}nm.png"), cv2.IMREAD_GRAYSCALE)
        dark = cv2.imread(os.path.join(base, refl0.frames_dir, f"{nm}nm.png"), cv2.IMREAD_GRAYSCALE)
        if white is None or dark is None or white.shape != dark.shape:
            continue
        saturated = cv2.dilate((white >= SATURATION_RAW_THRESHOLD).astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
        white_f = cv2.GaussianBlur(white.astype(np.float32), (0, 0), REFL_PIXEL_BLUR_SIGMA)
        dark_f = cv2.GaussianBlur(dark.astype(np.float32), (0, 0), REFL_PIXEL_BLUR_SIGMA)
        denom = white_f - dark_f
        bx, by = max(0, refl.bbox_x), max(0, refl.bbox_y)
        plate = white_f[by:by + max(1, refl.bbox_h), bx:bx + max(1, refl.bbox_w)]
        off_plate = (white_f < REFL_PIXEL_MIN_WHITE_FRAC * float(np.median(plate))) if plate.size else np.zeros_like(saturated)
        denom[(denom < MIN_REFLECTANCE_RANGE) | saturated | off_plate] = np.nan
        maps[nm] = (dark_f, denom)
    if not maps:
        return None
    with _pixel_cal_lock:
        _pixel_cal_cache.clear()        # 1 projeto por vez: ~64 MB, pesa no Pi
        _pixel_cal_cache[key] = maps
    return maps


def _pixel_cal_ok(refl, refl0):
    """O modo pixel a pixel tem as fotos inteiras dessa calibracao em disco?"""
    if not (refl and refl0 and refl.frames_dir and refl0.frames_dir):
        return False
    base = os.path.join(settings.MEDIA_ROOT, "reflectance_parametrization")
    return all(os.path.exists(os.path.join(base, d, f"{nm}nm.png"))
               for d in (refl.frames_dir, refl0.frames_dir) for nm in LED_BANDS)


def _reflectance_map(gray, nm, pixcal):
    """Reflectancia (fracao, float32) de cada pixel de uma foto CRUA em cinza,
    no modo pixel a pixel. NaN onde a calibracao nao e confiavel. None se a
    banda nao tem calibracao ou o tamanho nao bate."""
    if not pixcal or nm not in pixcal:
        return None
    dark, denom = pixcal[nm]
    if gray.shape[:2] != dark.shape:
        return None
    return (gray.astype(np.float32) - dark) / denom


def _normalize_band(frame, nm, refl, refl0, pixcal=None):
    """Versao normalizada (0-255 = 0-100%) de uma foto pra exibicao/calibrated/:
    modo media -> _normalize_frame de sempre; modo pixel (pixcal) -> pixel a pixel."""
    if pixcal is None:
        return _normalize_frame(frame, refl.means.get(nm), refl0.means.get(nm))
    if nm not in pixcal:
        return None
    dark, denom = pixcal[nm]
    if frame.shape[:2] != dark.shape:
        return None
    f = frame.astype(np.float32)
    if f.ndim == 3:
        dark, denom = dark[..., None], denom[..., None]
    scaled = np.nan_to_num((f - dark) / denom * 255.0, nan=0.0)
    return np.clip(scaled, 0, 255).astype(np.uint8)


def _project_pixcal(project, refl, refl0):
    """Mapas da calibracao se o projeto esta em modo pixel a pixel, senao None (modo media)."""
    return _pixel_calibration(refl, refl0) if _pixel_mode(project) else None


# RGB artificial ("natural color"): usa as 3 bandas mais proximas do visivel
# como canal R/G/B -- so pra VISUALIZACAO (galeria e a imagem de referencia
# onde o usuario seleciona os ROIs no Annotate). Os calculos de reflectancia
# continuam usando cada banda bruta individualmente, isso nunca entra neles.
RGB_COMPOSITE_BANDS = {"r": "660", "g": "520", "b": "460"}


def _rgb_composite(frames, refl, refl0, pixcal=None):
    """Monta a composicao a partir dos frames em memoria (mesmos usados pra
    salvar raw/normalized). Usa a versao normalizada de cada canal quando ha
    calibracao (bandas ficam comparaveis em brilho entre si), senao cai pra
    crua. None se alguma das 3 bandas nao foi capturada."""
    channels = {}
    for ch, nm in RGB_COMPOSITE_BANDS.items():
        frame = frames.get(nm)
        if frame is None:
            return None
        norm = _normalize_band(frame, nm, refl, refl0, pixcal) if (refl and refl0) else None
        channels[ch] = norm if norm is not None else frame
    b = cv2.cvtColor(channels["b"], cv2.COLOR_BGR2GRAY)
    g = cv2.cvtColor(channels["g"], cv2.COLOR_BGR2GRAY)
    r = cv2.cvtColor(channels["r"], cv2.COLOR_BGR2GRAY)
    return cv2.merge([b, g, r])


# Captura fica em memoria ate o usuario confirmar com um nome (data_acquisition_save).
# Uma nova captura substitui a anterior se nao tiver sido salva.
_acquisition_capture = {}          # {"session": str, "frames": {nm: ndarray}, "means": {...}, "reflectance": {...}}
_acquisition_lock = threading.Lock()


@login_required
def data_acquisition_capture(request):
    """Tira 1 foto por banda (LED_BANDS, brilho cheio) -- mesma rotina da
    calibracao de reflectancia 100%. NAO salva nada ainda: guarda os frames
    em memoria e devolve, pra cada banda, a foto normalizada (branco/escuro
    de referencia -> 255/0) pra exibicao. So grava em disco/banco quando o
    usuario confirmar com um nome (ver data_acquisition_save)."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    missing = _missing_calibrations(project)
    if missing:
        return JsonResponse({"ok": False,
            "error": "Complete a calibração antes de adquirir dados — falta: " + ", ".join(missing) + "."},
            status=409)
    if not _stop_active_stream():
        return JsonResponse({"ok": False,
            "error": "O stream anterior ainda está encerrando, tente de novo."}, status=503)

    pi = get_pi()
    _use_capture_mode(project)
    bparams = _band_capture_params(project)
    cam = _ensure_camera_settings(project)
    fluor_plan = _routine_fluor_plan(project)
    empty = _empty_filter(project)
    filters = {f.index: f for f in FilterPosition.objects.filter(project=project)}
    for nm in LED_BANDS:
        _cancel_led_off(nm)
    for pin in LED_BANDS.values():
        _led_set(pi, pin, 0)

    means = {}
    frames = {}
    fluor = {}
    try:
        # 1a posicao da rotina: SEMPRE vai ao fim de curso e depois ao Vazio
        try:
            _goto_filter(pi, empty, home=True)
        except FilterMoveError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=409)

        # Etapa 1 -- reflectancia, as 8 bandas (igual sempre foi)
        for nm, pin in LED_BANDS.items():
            bp = bparams.get(nm)
            _led_set(pi, pin, bp.intensity if bp else BAND_DEFAULT_INTENSITY)
            # le frames de verdade (descartando) durante a estabilizacao, em
            # vez de dormir com a camera fechada -- e o que deixa o
            # auto-exposure convergir de fato (ver capture_stabilized). Mesma
            # exposicao manual por banda usada na calibracao de reflectancia
            # (100% e 0%), senao a formula (raw-dark)/(white-dark) nao bate --
            # a nao ser que o toggle "automatica" (card Iluminacao) esteja ligado.
            frame = camera.capture_stabilized(LED_STABILIZE_SECONDS,
                exposure=_capture_exposure(cam, bp))
            _led_set(pi, pin, 0)
            time.sleep(1.5)
            if frame is None:
                return JsonResponse({"ok": False,
                    "error": f"Sem imagem da câmera (banda {nm}nm)."}, status=409)
            means[nm] = round(float(frame.mean()), 2)
            frames[nm] = frame

        # Etapas de fluorescencia, agrupadas por filtro e na ordem da roda
        # (posicao mais perto do fim de curso primeiro): a roda anda A -> B
        # direto, uma vez por filtro, sem voltar ao fim de curso.
        groups = {}
        for entry in fluor_plan:
            groups.setdefault(entry["filter_index"], []).append(entry)
        for idx in sorted(groups, key=lambda i: abs(filters[i].steps)):
            try:
                _goto_filter(pi, filters[idx], home=False)
            except FilterMoveError as e:
                return JsonResponse({"ok": False, "error": str(e)}, status=409)
            for entry in groups[idx]:
                result = _capture_fluorescence(pi, entry)
                if result is None:
                    return JsonResponse({"ok": False,
                        "error": f"Sem imagem da câmera (fluorescência {_fluor_label(entry)})."}, status=409)
                fluor[entry["key"]] = result
    finally:
        for pin in LED_BANDS.values():
            _led_set(pi, pin, 0)
        camera.release()
        # deixa a roda no Vazio (preview normal); se o motor falhar aqui nao
        # derruba a captura ja feita
        try:
            if fluor_plan:
                _goto_filter(pi, empty, home=False)
        except Exception as e:   # noqa: BLE001 -- best effort
            print(f"Nao consegui voltar a roda pro Vazio: {e}")

    refl = ReflectanceCalibration.objects.filter(project=project).first()
    refl0 = ReflectanceZeroCalibration.objects.filter(project=project).first()
    has_calibration = bool(refl and refl0)
    pixcal = _project_pixcal(project, refl, refl0) if has_calibration else None

    session = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    with _acquisition_lock:
        _acquisition_capture.clear()
        _acquisition_capture['session'] = session
        _acquisition_capture['frames'] = frames
        _acquisition_capture['fluor'] = fluor

    fluor_images = []
    for k, v in fluor.items():
        # escala fixa do canal no projeto; canal novo (ainda sem escala): a
        # que ele vai ganhar ao salvar (automatica, ja contando esta captura)
        scale = _fluor_scale_of(project, k) or _fluor_auto_scale(project, k, v["signal"])
        fluor_images.append({"key": k, "label": _fluor_label(v["meta"]),
                             "image": _encode_thumb_b64(_fluor_display(v["signal"], scale), colorize=True),
                             "scale": scale, "scale_txt": _fmt_counts(scale),
                             "mean_signal": round(float(v["signal"].mean()), 2),
                             "p99_signal": round(float(np.percentile(v["signal"], 99)), 2),
                             "over_pct": round(float((v["signal"] > scale).mean() * 100), 2) if scale else 0})

    images = {}
    for nm, frame in frames.items():
        # so preview (o save de verdade le de _acquisition_capture['frames'],
        # os frames crus guardados acima) -- colorido pra facilitar visualizar
        # (miniatura JPEG -- ver _encode_thumb_jpeg; 16 PNGs cheios em base64
        # davam ~20MB de JSON e seguravam a volta do stream)
        raw_data = _encode_thumb_b64(frame, colorize=True)
        norm_data = None
        if has_calibration:
            norm = _normalize_band(frame, nm, refl, refl0, pixcal)
            if norm is not None:
                norm_data = _encode_thumb_b64(norm, colorize=True)
        images[nm] = {"raw": raw_data, "norm": norm_data}

    rgb_data = None
    rgb = _rgb_composite(frames, refl, refl0, pixcal)
    if rgb is not None:
        # RGB aparece maior na tela -- resolucao cheia, mas JPEG (so preview;
        # o rgb.png salvo no disco e gerado no save, nao daqui)
        rgb_data = _encode_thumb_b64(rgb, max_width=None)

    return JsonResponse({"ok": True, "session": session, "means": means,
                         "has_calibration": has_calibration,
                         "images": images, "rgb": rgb_data, "fluor": fluor_images})


def _capture_fluorescence(pi, entry):
    """Uma etapa de fluorescencia (a roda ja no filtro certo): escuro e aceso
    com a MESMA exposicao, LED em brilho maximo, camera em YUYV com quadros
    de ate 40 ms e media de varios (ver ArducamCamera.capture_fluor_mean).

    Valor salvo ("signal") = (aceso - escuro) / tempo de UM quadro em
    segundos = contagens por segundo acima do escuro. Independe do tempo
    escolhido (dobrar a exposicao dobra (aceso - escuro), e a divisao desfaz
    isso), entao amostras com exposicoes diferentes continuam comparaveis.
    NAO divide pelo branco: o alvo branco nao fluoresce.
    Retorna {"meta", "signal" (float32), "lit" (uint8, media acesa crua)}
    ou None se a camera falhar."""
    pin = LED_BANDS[entry["led"]]
    frame_units, n = ArducamCamera.fluor_plan(round(entry["exposure_ms"] * 10))
    try:
        dark, lit = camera.capture_fluor_mean(frame_units, n,
                                              before_lit=lambda: _led_set(pi, pin, CAPTURE_DC))
    finally:
        _led_set(pi, pin, 0)
    if dark is None or lit is None:
        return None
    frame_s = frame_units / 10000.0
    signal = np.clip(lit - dark, 0, None) / frame_s
    meta = {k: entry[k] for k in ("key", "led", "filter_index", "filter_name", "cutoff_nm", "exposure_ms")}
    meta.update({"frame_ms": frame_units / 10, "frames": n,
                 "dark_mean": round(float(dark.mean()), 2),
                 "saturated_pct": round(float((lit >= SATURATION_RAW_THRESHOLD).mean() * 100), 3)})
    return {"meta": meta, "signal": signal.astype(np.float32),
            "lit": np.clip(lit, 0, 255).astype(np.uint8)}


def _fluor_display(signal, scale=None):
    """So EXIBICAO: converte o sinal de fluorescencia (contagens/s, float) pra
    0-255 de forma LINEAR, com `scale` contagens/s = 255 (topo da cor). Com a
    escala fixa do canal no projeto (Project.fluor_scale), a mesma cor quer
    dizer a mesma intensidade em todas as imagens desse canal. Sem escala
    (None): usa o percentil 99,9 da propria imagem -- so pra uma previa."""
    hi = float(scale) if scale else float(np.percentile(signal, 99.9))
    if hi <= 0:
        return np.zeros(signal.shape, np.uint8)
    return np.clip(signal / hi * 255.0, 0, 255).astype(np.uint8)


# Escala automatica = maior percentil 99,9 entre as imagens do canal, com
# folga, arredondada pra um numero "redondo" (fica legivel na legenda).
FLUOR_SCALE_HEADROOM = 1.2
FLUOR_SCALE_STEPS = (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10)


def _nice_ceil(x):
    if not x or x <= 0:
        return None
    e = 10 ** np.floor(np.log10(x))
    for m in FLUOR_SCALE_STEPS:
        if m * e >= x:
            return float(round(m * e, 6))
    return float(10 * e)


def _fluor_npy_path(acq, key):
    return os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder, FLUOR_DIR, f"{key}.npy")


def _project_fluor_acqs(project, key):
    """Aquisicoes salvas do projeto que tem o canal `key` (com o .npy em disco)."""
    out = []
    for acq in DataAcquisition.objects.filter(project=project).exclude(folder=""):
        if any(m.get("key") == key for m in (acq.fluorescence or [])) and os.path.exists(_fluor_npy_path(acq, key)):
            out.append(acq)
    return out


def _fluor_auto_scale(project, key, extra_signal=None):
    """Escala automatica do canal: maior p99,9 entre as aquisicoes salvas
    (e `extra_signal`, a captura ainda nao salva) x folga, arredondada."""
    peaks = [float(np.percentile(np.load(_fluor_npy_path(a, key)), 99.9))
             for a in _project_fluor_acqs(project, key)]
    if extra_signal is not None:
        peaks.append(float(np.percentile(extra_signal, 99.9)))
    return _nice_ceil(max(peaks) * FLUOR_SCALE_HEADROOM) if peaks else None


def _fluor_scale_of(project, key):
    v = (project.fluor_scale or {}).get(key) if project else None
    return float(v) if v else None


def _rerender_fluor_pngs(project, keys):
    """Regrava o PNG de exibicao (fluorescence/<key>.png) de todas as
    aquisicoes do projeto nesses canais, com a escala atual."""
    for key in keys:
        scale = _fluor_scale_of(project, key)
        for acq in _project_fluor_acqs(project, key):
            sig = np.load(_fluor_npy_path(acq, key))
            cv2.imwrite(os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder, FLUOR_DIR, f"{key}.png"),
                        _fluor_display(sig, scale))


def _ensure_fluor_scales(project):
    """Canais que ja tem aquisicao salva mas ainda nao tem escala (dados de
    antes da escala fixa existir): define a automatica e regrava os PNGs."""
    if not project:
        return
    keys = []
    for acq in DataAcquisition.objects.filter(project=project).exclude(folder=""):
        for m in (acq.fluorescence or []):
            if m.get("key") and m["key"] not in keys:
                keys.append(m["key"])
    missing = [k for k in keys if not _fluor_scale_of(project, k)]
    if not missing:
        return
    scales = dict(project.fluor_scale or {})
    for k in missing:
        auto = _fluor_auto_scale(project, k)
        if auto:
            scales[k] = auto
    project.fluor_scale = scales
    project.save(update_fields=["fluor_scale"])
    _rerender_fluor_pngs(project, missing)


def _fmt_counts(v):
    """2000.0 -> "2.000" (pt-BR, sem casas se for inteiro)."""
    if v is None:
        return "—"
    txt = f"{v:,.0f}" if float(v).is_integer() or v >= 100 else f"{v:,.1f}"
    return txt.replace(",", "X").replace(".", ",").replace("X", ".")


@login_required
def data_acquisition_save(request):
    """Confirma a captura em memoria: grava a foto CRUA e a NORMALIZADA de
    cada banda em disco e cria o registro no banco (created = agora, o
    momento do salvamento -- nao o da captura)."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    data = json.loads(request.body or "{}")
    name = (data.get('name') or "").strip()
    if not name:
        return JsonResponse({"ok": False, "error": "Dê um nome pra amostra antes de salvar."}, status=400)

    with _acquisition_lock:
        session = _acquisition_capture.get('session')
        frames = _acquisition_capture.get('frames')
        fluor = _acquisition_capture.get('fluor') or {}

    if not frames or data.get('session') != session:
        return JsonResponse({"ok": False,
            "error": "Captura expirada — adquira os dados de novo."}, status=409)

    folder = _dated_name(project, name)
    out_dir = os.path.join(settings.MEDIA_ROOT, "acquisitions", folder)
    os.makedirs(os.path.join(out_dir, "raw"), exist_ok=True)
    os.makedirs(os.path.join(out_dir, CALIBRATED_DIR), exist_ok=True)

    refl = ReflectanceCalibration.objects.filter(project=project).first()
    refl0 = ReflectanceZeroCalibration.objects.filter(project=project).first()
    has_calibration = bool(refl and refl0)
    pixcal = _project_pixcal(project, refl, refl0) if has_calibration else None

    for nm, frame in frames.items():
        cv2.imwrite(os.path.join(out_dir, "raw", f"{nm}nm.png"), frame)
        if has_calibration:
            norm = _normalize_band(frame, nm, refl, refl0, pixcal)
            if norm is not None:
                cv2.imwrite(os.path.join(out_dir, CALIBRATED_DIR, f"{nm}nm.png"), norm)

    rgb = _rgb_composite(frames, refl, refl0, pixcal)
    if rgb is not None:
        cv2.imwrite(os.path.join(out_dir, "rgb.png"), rgb)

    # Fluorescencia: valor de verdade no .npy (contagens/s, float32); o .png
    # e so pra exibir; raw/<key>.png e a media acesa crua (conferencia)
    fluor_meta = []
    if fluor:
        os.makedirs(os.path.join(out_dir, FLUOR_DIR), exist_ok=True)
        scales = dict(project.fluor_scale or {})
        new_keys = [k for k in fluor if not scales.get(k)]
        for k in new_keys:   # 1a aquisicao do canal: escala automatica, fica fixa dai pra frente
            auto = _fluor_auto_scale(project, k, fluor[k]["signal"])
            if auto:
                scales[k] = auto
        if new_keys:
            project.fluor_scale = scales
            project.save(update_fields=["fluor_scale"])
        for key, v in fluor.items():
            np.save(os.path.join(out_dir, FLUOR_DIR, f"{key}.npy"), v["signal"])
            cv2.imwrite(os.path.join(out_dir, FLUOR_DIR, f"{key}.png"),
                        _fluor_display(v["signal"], scales.get(key)))
            cv2.imwrite(os.path.join(out_dir, "raw", f"{key}.png"), v["lit"])
            fluor_meta.append(v["meta"])

    acq = DataAcquisition.objects.create(name=name, folder=folder, project=project,
                                         fluorescence=fluor_meta)

    with _acquisition_lock:
        _acquisition_capture.clear()

    return JsonResponse({"ok": True, "id": acq.id, "name": acq.name,
                         "created": acq.created.isoformat(), "folder": folder})


@login_required
def data_acquisition_delete(request, acq_id):
    """Apaga uma aquisicao: registro no banco (Annotation e ROIMeasurement
    ligados somem junto, via CASCADE) + a pasta com as fotos em
    projects/acquisitions/<folder>/ (via signals.delete_acquisition_folder,
    disparado no post_delete -- mesmo signal que cuida da limpeza quando a
    aquisicao some em cascata junto com o projeto). Irreversivel -- so
    aceita apagar aquisicao do projeto ativo (nao um id de outro projeto)."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    acq = DataAcquisition.objects.filter(id=acq_id, project=project).first()
    if not acq:
        return JsonResponse({"ok": False, "error": "Aquisição não encontrada."}, status=404)

    acq.delete()
    return JsonResponse({"ok": True})


# Limite de aquisicoes por download em lote -- cada uma tem ~17 PNGs
# (raw + calibrated + rgb), entao um zip sem limite pode ficar gigante e
# travar o navegador/servidor. 30 e um teto razoavel pra rodar num Raspberry Pi.
MAX_ZIP_DOWNLOAD_ACQUISITIONS = 30


@login_required
def data_acquisition_download_zip(request):
    """Baixa as pastas (raw/ + calibrated/ + rgb.png) das aquisicoes -- uma
    aquisicao antiga com calibrated/ sai no zip ja como calibrated/ --
    selecionadas, uma por uma, dentro de um unico .zip -- mesma logica de
    selecao dos botoes de exportar (ids do projeto ativo). Escreve num
    arquivo temporario em disco (nao em memoria) pra nao estourar RAM com
    varias aquisicoes de uma vez."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    ids = (json.loads(request.body or "{}")).get('ids') or []
    if not ids:
        return JsonResponse({"ok": False, "error": "Nenhuma aquisição selecionada."}, status=400)
    if len(ids) > MAX_ZIP_DOWNLOAD_ACQUISITIONS:
        return JsonResponse({"ok": False,
            "error": f"Máximo de {MAX_ZIP_DOWNLOAD_ACQUISITIONS} imagens por download "
                     f"(selecionadas: {len(ids)})."}, status=400)

    acquisitions = list(DataAcquisition.objects.filter(id__in=ids, project=project))
    if not acquisitions:
        return JsonResponse({"ok": False, "error": "Nenhuma aquisição encontrada."}, status=404)

    jobs_files = []  # (caminho no disco, nome dentro do zip)
    for acq in acquisitions:
        if not acq.folder:
            continue
        folder_path = os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder)
        if not os.path.isdir(folder_path):
            continue
        for dirpath, _dirnames, filenames in os.walk(folder_path):
            for fname in filenames:
                fpath = os.path.join(dirpath, fname)
                rel = os.path.relpath(fpath, folder_path)
                parts = rel.split(os.sep)
                if parts[0] == LEGACY_CALIBRATED_DIR:
                    parts[0] = CALIBRATED_DIR
                arcname = os.path.join(acq.folder, *parts)  # acq.folder ja e unico/datado
                jobs_files.append((fpath, arcname))

    def work(report):
        def write(fh):
            with zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED) as zf:
                for i, (fpath, arcname) in enumerate(jobs_files):
                    zf.write(fpath, arcname)
                    report((i + 1) / len(jobs_files))
        return _write_temp_file(".zip", write)

    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    job_id = _export_job_start(request.user, f"aquisicoes_{stamp}.zip", work)
    return JsonResponse({"job": job_id})


# ─────────────────────────────────────────────────────────────
# Projetos & Analysis -- port da annotation tool (Resonon-Pika-L-...)
#
# Diferencas do app original (Flask + arquivos):
#  - "projeto" agrupa DataAcquisition (nao mais uma pasta de .hdr no disco).
#  - anotacao e sempre feita na banda de referencia fixa REFL_BASE_BAND (a
#    camera e fixa, entao a mesma regiao vale conceitualmente pras 8 bandas).
#  - projeto ativo fica na sessao do navegador (nao um config.json global).
#  - modelos YOLO sao enviados por upload (FileField) em vez de um caminho
#    local escolhido com dialogo do tkinter -- o app roda num servidor
#    acessado pelo navegador, o dialogo local nao faz sentido aqui.
#  - ultralytics (YOLO) e importado tardiamente: se nao estiver instalado,
#    o resto do app continua funcionando normalmente.
# ─────────────────────────────────────────────────────────────
ANNOTATION_BAND = REFL_BASE_BAND  # banda usada como base pra anotar/segmentar


# Pasta das bandas CALIBRADAS (reflectancia 0-255 = 0-100%) dentro de cada
# aquisicao. Chamava "calibrated/" ate 2026-10-12 -- aquisicoes antigas que ainda
# nao foram renomeadas (comando `manage.py rename_calibrated_dirs`) continuam
# sendo lidas pelo nome antigo; tudo que e GRAVADO vai pra CALIBRATED_DIR.
CALIBRATED_DIR = "calibrated"
LEGACY_CALIBRATED_DIR = "normalized"
FLUOR_DIR = "fluorescence"   # canais de fluorescencia (ver DataAcquisition.fluorescence)


def _acquisition_fluor_thumbs(acq):
    """Canais de fluorescencia salvos numa aquisicao, prontos pra tela:
    [{"key", "label", "url" (PNG de exibicao, colorido), "thumb_url", "scale"}].
    Garante antes a escala fixa dos canais (aquisicoes antigas)."""
    if acq and acq.folder and acq.fluorescence and acq.project:
        _ensure_fluor_scales(acq.project)
    out = []
    for meta in (acq.fluorescence or []) if acq and acq.folder else []:
        path = os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder, FLUOR_DIR, f"{meta['key']}.png")
        if not os.path.exists(path):
            continue
        url = _spectral_url(f"{settings.MEDIA_URL}acquisitions/{acq.folder}/{FLUOR_DIR}/{meta['key']}.png")
        scale = _fluor_scale_of(acq.project, meta["key"])
        out.append({"key": meta["key"], "label": _fluor_label(meta), "url": url, "thumb_url": url + "?thumb=1",
                    "exposure_ms": meta.get("exposure_ms"), "scale": scale, "scale_txt": _fmt_counts(scale)})
    return out


def _acquisition_calibrated_subdir(acq):
    """Nome da pasta calibrada que existe em disco pra essa aquisicao
    (CALIBRATED_DIR, ou LEGACY_CALIBRATED_DIR numa aquisicao antiga), ou None."""
    if not acq.folder:
        return None
    base = os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder)
    for sub in (CALIBRATED_DIR, LEGACY_CALIBRATED_DIR):
        if os.path.isdir(os.path.join(base, sub)):
            return sub
    return None


def _acquisition_calibrated_path(acq, nm):
    """Caminho da banda calibrada em disco, ou None se ela nao existe --
    DataAcquisition nao guarda quais bandas tinham calibracao no momento do
    salvamento, entao confere o arquivo de verdade."""
    sub = _acquisition_calibrated_subdir(acq)
    if not sub:
        return None
    path = os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder, sub, f"{nm}nm.png")
    return path if os.path.exists(path) else None


def _acquisition_has_calibrated(acq, nm):
    return _acquisition_calibrated_path(acq, nm) is not None


def _acquisition_ref_subdir(acq):
    if _acquisition_has_calibrated(acq, ANNOTATION_BAND):
        return _acquisition_calibrated_subdir(acq)
    return "raw"


def _acquisition_rgb_path(acq):
    if not acq.folder:
        return None
    path = os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder, "rgb.png")
    return path if os.path.exists(path) else None


# ── Medicao por ROI (ROIMeasurement) ────────────────────────────────────────
# Poligono e elipse moram em campos SEPARADOS na Annotation (ver models.py) --
# nao precisa mais adivinhar qual e qual depois (era assim antes, so pela
# contagem de pontos, e um poligono desenhado a mao que calhasse de ter o
# mesmo tanto de pontos de uma elipse virava classificado errado).
ROI_POINT_RADIUS_PX = 8   # janela (em pixels) ao redor de um ROI tipo ponto, pra tirar a media


def _roi_mean(gray, contour, nan_aware=False):
    """Media (0-255) dos pixels de `gray` (array 2D) dentro do ROI descrito
    por `contour`. None se a regiao ficar vazia/fora da imagem. nan_aware:
    ignora NaN (mapa de reflectancia do modo pixel a pixel, ver _reflectance_map)."""
    def reduce(vals):
        if not vals.size:
            return None
        if nan_aware:
            ok = vals[np.isfinite(vals)]
            return float(ok.mean()) if ok.size else None
        return float(vals.mean())
    h, w = gray.shape[:2]
    kind = contour.get("shape")
    if kind == "box":
        x0, x1 = sorted((contour["x1"], contour["x2"]))
        y0, y1 = sorted((contour["y1"], contour["y2"]))
        x0, y0 = max(0, int(x0)), max(0, int(y0))
        x1, y1 = min(w, int(x1)), min(h, int(y1))
        return reduce(gray[y0:y1, x0:x1])
    if kind == "point":
        r = ROI_POINT_RADIUS_PX
        cx, cy = int(contour["x"]), int(contour["y"])
        x0, y0 = max(0, cx - r), max(0, cy - r)
        x1, y1 = min(w, cx + r), min(h, cy + r)
        return reduce(gray[y0:y1, x0:x1])
    pts = contour.get("points") or []
    if len(pts) < 3:
        return None
    mask = np.zeros((h, w), dtype=np.uint8)
    cv2.fillPoly(mask, [np.array(pts, dtype=np.int32)], 255)
    return reduce(gray[mask > 0])


def _roi_mask(shape_hw, contour):
    """Mascara booleana (h, w) do ROI -- mesma geometria de _roi_mean (box,
    janela de ROI_POINT_RADIUS_PX em volta do ponto, ou poligono/elipse).
    None se o ROI nao formar regiao."""
    h, w = shape_hw
    mask = np.zeros((h, w), dtype=np.uint8)
    kind = contour.get("shape")
    if kind == "box":
        x0, x1 = sorted((contour["x1"], contour["x2"]))
        y0, y1 = sorted((contour["y1"], contour["y2"]))
        mask[max(0, int(y0)):min(h, int(y1)), max(0, int(x0)):min(w, int(x1))] = 1
    elif kind == "point":
        r = ROI_POINT_RADIUS_PX
        cx, cy = int(contour["x"]), int(contour["y"])
        mask[max(0, cy - r):min(h, cy + r), max(0, cx - r):min(w, cx + r)] = 1
    else:
        pts = contour.get("points") or []
        if len(pts) < 3:
            return None
        cv2.fillPoly(mask, [np.array(pts, dtype=np.int32)], 1)
    return mask.astype(bool) if mask.any() else None


# Fundo da fluorescencia: anel em volta do ROI, a FLUOR_BG_GAP_PX da borda
# (pra nao pegar a borda da propria semente) e FLUOR_BG_WIDTH_PX de largura,
# sem os pixels de outros ROIs. Mediana (robusta a um reflexo ou pedaco de
# semente vizinha). Desconta o que a placa/fita fluoresce sozinha.
FLUOR_BG_GAP_PX = 6
FLUOR_BG_WIDTH_PX = 15


def _fluor_roi_values(signal, mask, exclude=None):
    """{"signal", "background", "net"} (contagens/s) de um ROI num canal de
    fluorescencia. background/net = None se nao sobrar anel de fundo."""
    if mask is None or not mask.any():
        return None
    sig = float(signal[mask].mean())
    m8 = mask.astype(np.uint8)
    k_gap = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * FLUOR_BG_GAP_PX + 1,) * 2)
    k_out = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,
                                      (2 * (FLUOR_BG_GAP_PX + FLUOR_BG_WIDTH_PX) + 1,) * 2)
    ring = cv2.dilate(m8, k_out).astype(bool) & ~cv2.dilate(m8, k_gap).astype(bool)
    if exclude is not None:
        ring &= ~exclude
    bg = float(np.median(signal[ring])) if ring.any() else None
    return {"signal": round(sig, 2),
            "background": round(bg, 2) if bg is not None else None,
            "net": round(sig - bg, 2) if bg is not None else None}


_fluor_cache = {}           # {(acq_id, folder): {key: ndarray float32}}
_fluor_cache_lock = threading.Lock()


def _acq_fluor_signals(acq):
    """{key: sinal de fluorescencia (float32, contagens/s)} da aquisicao, lido
    dos .npy (com cache das 2 ultimas -- a curva do Annotate pede a cada clique)."""
    if not acq or not acq.folder or not acq.fluorescence:
        return {}
    ck = (acq.id, acq.folder)
    with _fluor_cache_lock:
        if ck in _fluor_cache:
            return _fluor_cache[ck]
    out = {}
    for meta in acq.fluorescence:
        path = os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder, FLUOR_DIR, f"{meta['key']}.npy")
        if os.path.exists(path):
            out[meta["key"]] = np.load(path)
    with _fluor_cache_lock:
        while len(_fluor_cache) >= RAW_FRAMES_CACHE_SIZE:
            _fluor_cache.pop(next(iter(_fluor_cache)))
        _fluor_cache[ck] = out
    return out


def _fluor_labels(acq):
    return {m["key"]: _fluor_label(m) for m in (acq.fluorescence or [])}


def _roi_area_px(contour):
    """Area (em px^2) do ROI descrito por `contour` -- None pra "point" (nunca
    capturou um contorno de verdade, so um raio fixo de amostragem em torno
    de um clique). "box" e area trivial (largura x altura); ellipse/polygon
    usam a formula do poligono (shoelace) nos pontos -- funciona pra
    QUALQUER forma fechada, incluindo a elipse do Annotate (ja vira poligono
    de 32 pontos por baixo do capo, ver ELLIPSE_PTS em annotate.html), sem
    precisar assumir nada sobre orientacao."""
    kind = contour.get("shape")
    if kind == "box":
        return abs(contour["x2"] - contour["x1"]) * abs(contour["y2"] - contour["y1"])
    if kind == "point":
        return None
    pts = contour.get("points") or []
    if len(pts) < 3:
        return None
    area2 = 0.0
    n = len(pts)
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        area2 += x0 * y1 - x1 * y0
    return abs(area2) / 2.0


def _roi_bbox_px(contour):
    """(largura, altura) em px da caixa delimitadora ALINHADA AOS EIXOS DA
    IMAGEM (nao ao eixo natural do objeto) -- maior distancia em x e em y
    entre os pontos do contorno. So uma REFERENCIA aproximada, nao uma
    medida precisa de comprimento/largura: se o objeto estiver rotacionado
    em relacao a camera, os dois valores ficam inflados (decisao consciente,
    ver conversa sobre ROIMeasurement.bbox_width_px/height_px). (None, None)
    pra "point" (mesmo motivo de _roi_area_px)."""
    kind = contour.get("shape")
    if kind == "box":
        return abs(contour["x2"] - contour["x1"]), abs(contour["y2"] - contour["y1"])
    if kind == "point":
        return None, None
    pts = contour.get("points") or []
    if len(pts) < 2:
        return None, None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return max(xs) - min(xs), max(ys) - min(ys)


def _reflectance_maps(frames, refl, refl0, pixcal):
    """{nm: mapa de reflectancia (fracao 0-1, float32, ja limitado a 0-100%)}
    a partir das fotos CRUAS em cinza, no modo do projeto: pixcal (pixel a
    pixel) ou a media da regiao (refl/refl0.means). Banda sem calibracao
    confiavel fica de fora; pixel sem calibracao confiavel (so no modo pixel) e NaN."""
    maps = {}
    for nm, gray in frames.items():
        if pixcal:
            rmap = _reflectance_map(gray, nm, pixcal)
        else:
            white, dark = refl.means.get(nm), refl0.means.get(nm)
            if (white is None or dark is None or (white - dark) < MIN_REFLECTANCE_RANGE
                    or white >= SATURATION_RAW_THRESHOLD):
                continue
            rmap = (gray.astype(np.float32) - dark) / (white - dark)
        if rmap is not None:
            maps[nm] = np.clip(rmap, 0.0, 1.0)   # NaN continua NaN
    return maps


def _roi_reflectance(gray, rmap, contour):
    """Reflectancia (%) do ROI: media do mapa de reflectancia (ja limitado a
    0-100%) dentro da regiao. None se o ROI estiver saturado no sensor (media
    crua >= SATURATION_RAW_THRESHOLD) ou sem nenhum pixel com calibracao."""
    raw = _roi_mean(gray, contour)
    if raw is None or raw >= SATURATION_RAW_THRESHOLD or rmap is None:
        return None
    frac = _roi_mean(rmap, contour, nan_aware=True)
    return round(frac * 100, 2) if frac is not None else None


@login_required
def roi_measurement_compute(request, acq_id):
    """Calcula a media por banda de cada ROI desenhado no Annotate (boxes,
    poligonos -- classificados em circulo/elipse/organico -- e pontos) e
    SUBSTITUI as ROIMeasurement dessa aquisicao pelas novas (apaga as
    antigas primeiro, senao acumula linha obsoleta toda vez que o usuario
    redesenha e recalcula -- mesma logica das calibracoes unicas)."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    if not project:
        return JsonResponse({"ok": False, "error": "Selecione um projeto na Home."}, status=400)
    acq = _owned_acquisition(request, acq_id)
    if not acq:
        return JsonResponse({"ok": False, "error": "Aquisição não encontrada."}, status=404)
    if acq.project_id != project.id:
        return JsonResponse({"ok": False, "error": "Essa aquisição pertence a outro projeto."}, status=403)

    ann = getattr(acq, 'annotation', None)
    if not ann or not (ann.boxes or ann.ellipses or ann.polygons or ann.points):
        return JsonResponse({"ok": False,
            "error": "Nenhum ROI desenhado ainda — use box/elipse/polígono/ponto no Annotate."}, status=400)
    if not acq.folder:
        return JsonResponse({"ok": False, "error": "Aquisição sem fotos salvas."}, status=409)

    # SEMPRE "raw" aqui, nunca a calibrada -- calibrated/ ja saiu de
    # _normalize_frame() (dark_mean->0, white_mean->255, ver
    # data_acquisition_save), ou seja, ja E a reflectancia (calibracao ja
    # aplicada, so pra pre-visualizacao). Ler dali e aplicar
    # a calibracao DE NOVO em cima (_reflectance_maps) aplica ela duas vezes
    # (f(f(x)), nao idempotente) -- e o que causava reflectancia negativa e
    # >100% erraticas, nao ruido de medicao de verdade. _acquisition_ref_subdir
    # (que prefere normalized) e so pra imagem de REFERENCIA VISUAL no
    # Annotate/galeria, nao serve pra esse calculo.
    frames = {}
    for nm in LED_BANDS:
        path = os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder, "raw", f"{nm}nm.png")
        img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if img is not None:
            frames[nm] = img
    if not frames:
        return JsonResponse({"ok": False, "error": "Nenhuma foto encontrada em disco pra essa aquisição."}, status=409)

    refl = ReflectanceCalibration.objects.filter(project=project).first()
    refl0 = ReflectanceZeroCalibration.objects.filter(project=project).first()
    has_calibration = bool(refl and refl0)
    pixcal = _project_pixcal(project, refl, refl0) if has_calibration else None
    refl_maps = _reflectance_maps(frames, refl, refl0, pixcal) if has_calibration else {}
    geo = GeometricCalibration.objects.filter(project=project).first()  # opcional -- nao bloqueia nada

    rois = []   # [(method, label, contour), ...]
    for box, lbl in zip(ann.boxes, ann.labels or [""] * len(ann.boxes)):
        rois.append((ROIMeasurement.SelectionMethod.BOX, lbl,
                    {"shape": "box", "x1": box[0], "y1": box[1], "x2": box[2], "y2": box[3]}))
    for pts, lbl in zip(ann.ellipses, ann.ellipse_labels or [""] * len(ann.ellipses)):
        rois.append((ROIMeasurement.SelectionMethod.ELLIPSE, lbl, {"shape": "ellipse", "points": pts}))
    for pts, lbl in zip(ann.polygons, ann.poly_labels or [""] * len(ann.polygons)):
        rois.append((ROIMeasurement.SelectionMethod.POLYGON, lbl, {"shape": "polygon", "points": pts}))
    for pt, lbl in zip(ann.points, ann.point_labels or [""] * len(ann.points)):
        rois.append((ROIMeasurement.SelectionMethod.POINT, lbl,
                    {"shape": "point", "x": pt[0], "y": pt[1]}))

    # Fluorescencia: mascara de cada ROI + uniao de todos (o anel de fundo de
    # um ROI nao pode cair dentro de outro ROI, ex.: a semente vizinha)
    fluor_signals = _acq_fluor_signals(acq)
    roi_masks, all_rois = [], None
    if fluor_signals:
        hw = next(iter(fluor_signals.values())).shape[:2]
        roi_masks = [_roi_mask(hw, c) for _m, _l, c in rois]
        all_rois = np.zeros(hw, dtype=bool)
        for m in roi_masks:
            if m is not None:
                all_rois |= m

    counters = {}
    rows = []
    for i_roi, (method, lbl, contour) in enumerate(rois):
        counters[method] = counters.get(method, 0) + 1
        fluorescence = {}
        for key, sig in fluor_signals.items():
            vals = _fluor_roi_values(sig, roi_masks[i_roi], all_rois)
            if vals:
                fluorescence[key] = vals
        means = {}
        for nm, gray in frames.items():
            v = _roi_mean(gray, contour)
            if v is not None:
                means[nm] = round(v, 2)
        reflectance = {}
        if has_calibration:
            for nm in means:
                pct = _roi_reflectance(frames[nm], refl_maps.get(nm), contour)
                if pct is not None:
                    reflectance[nm] = pct

        area_px = _roi_area_px(contour)
        bbox_w_px, bbox_h_px = _roi_bbox_px(contour)
        area_mm2 = bbox_w_mm = bbox_h_mm = None
        if geo:
            mm2_per_px2 = geo.mm_per_pixel ** 2
            if area_px is not None:
                area_mm2 = round(area_px * mm2_per_px2, 4)
            if bbox_w_px is not None:
                bbox_w_mm = round(bbox_w_px * geo.mm_per_pixel, 3)
                bbox_h_mm = round(bbox_h_px * geo.mm_per_pixel, 3)

        rows.append(ROIMeasurement(
            project=project, acquisition=acq, method=method, index=counters[method],
            label=lbl or "", contour=contour, means=means, reflectance=reflectance,
            fluorescence=fluorescence,
            area_px=round(area_px, 2) if area_px is not None else None,
            bbox_width_px=round(bbox_w_px, 2) if bbox_w_px is not None else None,
            bbox_height_px=round(bbox_h_px, 2) if bbox_h_px is not None else None,
            area_mm2=area_mm2, bbox_width_mm=bbox_w_mm, bbox_height_mm=bbox_h_mm))

    ROIMeasurement.objects.filter(acquisition=acq).delete()
    ROIMeasurement.objects.bulk_create(rows)

    by_method = {}
    for r in rows:
        by_method[r.method] = by_method.get(r.method, 0) + 1

    return JsonResponse({"ok": True, "total": len(rows), "by_method": by_method})


# Fotos cruas das últimas aquisições abertas no Annotate: a curva espectral é
# pedida a cada seleção/edição de forma, e reler 8 PNGs do disco toda vez
# deixaria o clique lento (principalmente no Pi).
_raw_frames_cache = {}            # {(acq_id, folder): {nm: ndarray}}
_raw_frames_lock = threading.Lock()
RAW_FRAMES_CACHE_SIZE = 2


def _raw_frames(acq):
    key = (acq.id, acq.folder)
    with _raw_frames_lock:
        if key in _raw_frames_cache:
            return _raw_frames_cache[key]
    frames = {}
    for nm in LED_BANDS:
        path = os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder, "raw", f"{nm}nm.png")
        img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if img is not None:
            frames[nm] = img
    with _raw_frames_lock:
        while len(_raw_frames_cache) >= RAW_FRAMES_CACHE_SIZE:
            _raw_frames_cache.pop(next(iter(_raw_frames_cache)))
        _raw_frames_cache[key] = frames
    return frames


@login_required
def roi_spectrum(request, acq_id):
    """Curva espectral de UMA forma (selecionada no Annotate, salva ou não):
    reflectância média (%) da região em cada banda -- mesma conta de
    roi_measurement_compute (fotos CRUAS -> _reflectance_maps -> _roi_reflectance),
    então bate com o "Calcular ROIs". `shape` vem no formato de
    ROIMeasurement.contour: box (x1..y2), ellipse/polygon (points) ou point (x, y)."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    acq = _owned_acquisition(request, acq_id)
    if not acq or not acq.folder:
        return JsonResponse({"error": "Aquisição não encontrada."}, status=404)
    contour = (json.loads(request.body or "{}")).get("shape") or {}
    if contour.get("shape") not in ("box", "ellipse", "polygon", "point"):
        return JsonResponse({"error": "Forma inválida."}, status=400)
    frames = _raw_frames(acq)
    if not frames:
        return JsonResponse({"error": "Nenhuma foto encontrada em disco pra essa aquisição."}, status=409)
    refl = ReflectanceCalibration.objects.filter(project=acq.project).first()
    refl0 = ReflectanceZeroCalibration.objects.filter(project=acq.project).first()
    calibrated = bool(refl and refl0)
    pixcal = _project_pixcal(acq.project, refl, refl0) if calibrated else None
    refl_maps = _reflectance_maps(frames, refl, refl0, pixcal) if calibrated else {}
    bands = []
    for nm in LED_BANDS:
        gray = frames.get(nm)
        raw = _roi_mean(gray, contour) if gray is not None else None
        pct = None
        if raw is not None and calibrated:
            pct = _roi_reflectance(gray, refl_maps.get(nm), contour)
        bands.append({"nm": int(nm), "color": LED_COLORS[nm],
                      "raw": round(raw, 2) if raw is not None else None, "reflectance": pct})
    # fluorescencia da mesma forma (fundo = anel em volta, sem as outras
    # formas ja salvas no Annotate)
    fluor = []
    signals = _acq_fluor_signals(acq)
    if signals:
        hw = next(iter(signals.values())).shape[:2]
        mask = _roi_mask(hw, contour)
        exclude = _annotation_union_mask(getattr(acq, "annotation", None), hw)
        if exclude is not None and mask is not None:
            exclude &= ~mask
        labels = _fluor_labels(acq)
        for key, sig in signals.items():
            vals = _fluor_roi_values(sig, mask, exclude)
            if vals:
                fluor.append({"key": key, "label": labels.get(key, key), **vals})
    return JsonResponse({"ok": True, "calibrated": calibrated, "bands": bands, "fluor": fluor})


def _annotation_union_mask(ann, hw):
    """Uniao das mascaras de todas as formas salvas numa Annotation (ou None)."""
    if not ann:
        return None
    shapes = ([{"shape": "box", "x1": b[0], "y1": b[1], "x2": b[2], "y2": b[3]} for b in ann.boxes or []]
              + [{"shape": "ellipse", "points": p} for p in ann.ellipses or []]
              + [{"shape": "polygon", "points": p} for p in ann.polygons or []]
              + [{"shape": "point", "x": p[0], "y": p[1]} for p in ann.points or []])
    out = np.zeros(hw, dtype=bool)
    for s in shapes:
        m = _roi_mask(hw, s)
        if m is not None:
            out |= m
    return out


def _acquisition_ref_image_url(acq):
    """Imagem usada como fundo pra desenhar os ROIs (Annotate) e como
    thumbnail (Analysis). Prefere o RGB artificial (660/520/460 -> R/G/B,
    ver _rgb_composite) por ser bem mais facil de enxergar as sementes do que
    uma banda unica em cinza; cai pra ANNOTATION_BAND se o rgb.png nao existir
    (aquisicao antiga, de antes dessa composicao existir)."""
    if not acq.folder:
        return ""
    if _acquisition_rgb_path(acq):
        return f"{settings.MEDIA_URL}acquisitions/{acq.folder}/rgb.png"
    subdir = _acquisition_ref_subdir(acq)
    return f"{settings.MEDIA_URL}acquisitions/{acq.folder}/{subdir}/{ANNOTATION_BAND}nm.png"


def _acquisition_ref_image_path(acq):
    if not acq.folder:
        return None
    rgb_path = _acquisition_rgb_path(acq)
    if rgb_path:
        return rgb_path
    subdir = _acquisition_ref_subdir(acq)
    path = os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder, subdir, f"{ANNOTATION_BAND}nm.png")
    return path if os.path.exists(path) else None


def _load_ref_image(acq):
    """Le a imagem de referencia (BGR, como o cv2 espera) direto do disco."""
    path = _acquisition_ref_image_path(acq)
    if not path:
        return None
    return cv2.imread(path)


def _acq_image_dims(acq):
    img = _load_ref_image(acq)
    if img is None:
        return None
    h, w = img.shape[:2]
    return w, h


# ── Projetos ─────────────────────────────────────────────────────────────────

@login_required
def project_create(request):
    """Cria um projeto. Se `source_id` vier no corpo, clona a parametrizacao
    (filtros + intensidade/exposicao dos LEDs + Controles da Camera) desse
    outro projeto; senao, clona do projeto de referencia do sistema (ver
    _reference_project). Clonar a camera importa desde que
    projetos travados (ver _project_locked) viraram o caminho normal pra
    mudar qualquer parametro -- sem isso, cada projeto novo forcaria
    reconfigurar brilho/ganho/etc do zero so pra mudar uma banda. Calibracoes
    (espacial/reflectancia) NUNCA sao clonadas -- cada projeto precisa da
    sua propria, feita na hora, contra o setup fisico atual."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    data = json.loads(request.body or "{}")
    name = (data.get('name') or "").strip()
    if not name:
        return JsonResponse({"ok": False, "error": "Nome é obrigatório"}, status=400)
    if Project.objects.filter(owner=request.user, name=name).exists():
        return JsonResponse({"ok": False, "error": "Já existe um projeto com esse nome"}, status=400)

    source = _visible_projects(request).filter(id=data.get('source_id')).first() if data.get('source_id') else None
    if source is None:
        # sem projeto escolhido -> parte do projeto de referencia do sistema
        # (o "Projeto inicial" do Admin), valha pra qualquer usuario
        source = _reference_project()

    project = Project.objects.create(owner=request.user, name=name)
    _clone_param_rows(source, project)
    _ensure_param_rows(project)  # completa o que nao veio do clone

    request.session['active_project_id'] = project.id
    return JsonResponse({"ok": True, "id": project.id, "name": project.name})


def _reference_project():
    """Projeto de referencia do SISTEMA: o projeto padrao (is_default) do
    superusuario Admin -- o "Projeto inicial". E dele que todo projeto novo,
    de qualquer usuario, herda filtros/LEDs/camera quando nao se escolhe
    outro projeto pra clonar (project_create, e o "Projeto Inicial" que cada
    usuario novo ganha em signals.py). None se nao existir (banco zerado) --
    ai vale so o FILTER_DEFAULTS do codigo, via _ensure_param_rows."""
    from .signals import DEFAULT_SUPERUSER
    return (Project.objects.filter(owner__username=DEFAULT_SUPERUSER, is_default=True).first()
            or Project.objects.filter(owner__is_superuser=True, is_default=True).order_by('id').first())


def _clone_param_rows(source, project):
    """Copia a parametrizacao (filtros + intensidade/exposicao dos LEDs +
    Controles da Camera) de `source` pra `project`, que deve estar recem
    criado (sem essas linhas ainda). Calibracoes nunca sao copiadas.
    source=None nao faz nada."""
    if source is None or source.id == project.id:
        return
    for f in FilterPosition.objects.filter(project=source):
        FilterPosition.objects.create(project=project, index=f.index, name=f.name, steps=f.steps)
    for b in BandParameter.objects.filter(project=source):
        BandParameter.objects.create(project=project, nm=b.nm, order=b.order, intensity=b.intensity,
                                     exposure_time_absolute=b.exposure_time_absolute)
    source_cam = CameraSettings.objects.filter(project=source).first()
    if source_cam:
        cam_fields = CAMERA_INT_FIELDS + CAMERA_BOOL_FIELDS
        CameraSettings.objects.create(project=project,
            **{f: getattr(source_cam, f) for f in cam_fields})
    RoutineStep.objects.bulk_create(
        [RoutineStep(project=project, order=s.order, led=s.led, filter_index=s.filter_index,
                     exposure_ms=s.exposure_ms)
         for s in RoutineStep.objects.filter(project=source)])


@login_required
def project_select(request):
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    data = json.loads(request.body or "{}")
    project = _visible_projects(request).filter(id=data.get('id')).first()
    if not project:
        return JsonResponse({"ok": False, "error": "Projeto não encontrado"}, status=404)
    request.session['active_project_id'] = project.id
    return JsonResponse({"ok": True})


@login_required
def project_delete(request, project_id):
    """Apaga o projeto E TUDO que pertence a ele, sem meio-termo: aquisicoes
    (fotos das 8 bandas + arquivos em disco), anotacoes, medicoes de ROI e
    as 3 calibracoes (com a foto de referencia de cada uma) -- tudo
    on_delete=CASCADE (ver models.py), irreversivel. Antes as aquisicoes/
    calibracoes so perdiam o vinculo (SET_NULL) mas continuavam ocupando
    disco pra sempre, sem nenhuma tela no app capaz de alcancar ou apagar
    elas depois -- pior que apagar de vez. O aviso de confirmacao (JS, ver
    deleteProject) deixa isso explicito ANTES do usuario confirmar."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _visible_projects(request).filter(id=project_id).first()
    if not project:
        return JsonResponse({"ok": False, "error": "Projeto não encontrado"}, status=404)
    owner = project.owner
    was_default = project.is_default
    project.delete()
    if was_default:
        # sempre precisa sobrar um projeto padrao (pra clonar em projetos
        # novos) PRO MESMO DONO -- is_default nao atravessa usuario.
        promoted = Project.objects.filter(owner=owner).order_by('id').first()
        if promoted:
            promoted.is_default = True
            promoted.save(update_fields=['is_default'])
    if request.session.get('active_project_id') == project_id:
        remaining = _visible_projects(request).first()
        request.session['active_project_id'] = remaining.id if remaining else None
    return JsonResponse({"ok": True})


@login_required
def project_model_upload(request, project_id):
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    model_type = request.POST.get('type')
    if model_type not in ('seg', 'det', 'cls'):
        return JsonResponse({"ok": False, "error": "type deve ser 'seg', 'det' ou 'cls'"}, status=400)
    f = request.FILES.get('file')
    if not f:
        return JsonResponse({"ok": False, "error": "Nenhum arquivo enviado"}, status=400)
    project = _visible_projects(request).filter(id=project_id).first()
    if not project:
        return JsonResponse({"ok": False, "error": "Projeto não encontrado"}, status=404)
    setattr(project, f"model_{model_type}", f)
    project.save()
    return JsonResponse({"ok": True, "type": model_type, "name": f.name})


@login_required
@require_project
def machine_learning(request):
    """Pagina dedicada aos modelos do projeto ativo: upload de .pt pra
    segmentacao/deteccao YOLO (usados pelo botao 'IA' dentro do Annotate),
    empacotamento de dataset YOLO pra treinar essas duas fora do Pi (sem GPU
    aqui), e o ambiente de treino de verdade da classificacao (scikit-learn,
    roda no proprio Pi -- ver ml_classifier_train)."""
    project = _get_active_project(request)
    cls_dataset = {"n_samples": 0, "bands": [], "classes": {}, "ready": False,
                    "reason": "Selecione um projeto pra ver o dataset disponível."}
    seg_count = det_count = 0
    if project:
        _X, _y, band_list, class_counts = _roi_classifier_dataset(project)
        ready, reason = _dataset_readiness(class_counts)
        cls_dataset = {"n_samples": len(_X), "bands": band_list, "classes": class_counts,
                        "ready": ready, "reason": reason}
        anns = list(Annotation.objects.filter(acquisition__project=project))
        seg_count = sum(1 for a in anns if a.polygons or a.ellipses)
        det_count = sum(1 for a in anns if a.boxes)
    return render(request, "pages/machine_learning.html", {
        "active_project": project,
        "ml_algorithms": ML_ALGORITHMS,
        "cls_dataset": cls_dataset,
        "cls_model_info": (project.model_cls_info if project else {}) or {},
        "seg_annotated_count": seg_count,
        "det_annotated_count": det_count,
        "led_colors": LED_COLORS,
    })


# ── Annotations (grade de aquisicoes do projeto ativo) ─────────────────────────

@login_required
@require_project
def annotations_list(request):
    project = _get_active_project(request)
    acquisitions = []
    all_labels = set()
    all_notes = set()
    if project:
        for acq in project.acquisitions.all():
            ann = getattr(acq, 'annotation', None)
            n_boxes = len(ann.boxes) if ann else 0
            n_ellipses = len(ann.ellipses) if ann else 0
            n_polygons = len(ann.polygons) if ann else 0
            n_points = len(ann.points) if ann else 0
            image_label = ann.image_label if ann else ""
            if image_label:
                all_labels.add(image_label)
            image_note = ann.image_note if ann else ""
            if image_note:
                all_notes.add(image_note)
            acquisitions.append({
                "id": acq.id,
                "name": acq.name or f"Aquisição {acq.id}",
                "created": acq.created,
                "thumb_url": _acquisition_ref_image_url(acq),
                "annotated": n_boxes > 0 or n_ellipses > 0 or n_polygons > 0 or n_points > 0,
                "n_boxes": n_boxes, "n_ellipses": n_ellipses, "n_polygons": n_polygons, "n_points": n_points,
                "n_rois": acq.roi_measurements.count(),
                "image_label": image_label,
                "image_note": image_note,
            })
    total = len(acquisitions)
    annotated = sum(1 for a in acquisitions if a["annotated"])
    progress_pct = round(annotated / total * 100, 1) if total else 0
    has_models = {"seg": bool(project and project.model_seg),
                  "det": bool(project and project.model_det),
                  "cls": bool(project and project.model_cls)}
    return render(request, "pages/annotations.html", {
        "project": project, "acquisitions": acquisitions, "total": total,
        "annotated": annotated, "progress_pct": progress_pct,
        "all_labels": sorted(all_labels), "all_notes": sorted(all_notes), "has_models": has_models,
    })


def _fmt_area(area_px, area_mm2):
    """Prefere mm² (calibração espacial feita); cai pra px² quando não
    havia calibração no momento da medição -- nunca deixa em branco à toa,
    já que px² ainda é uma medida real, só não convertida."""
    if area_mm2 is not None:
        return f"{area_mm2:.2f} mm²"
    if area_px is not None:
        return f"{area_px:.1f} px²"
    return "—"


def _fmt_len(len_px, len_mm):
    """Mesma lógica de _fmt_area, pra largura/altura da caixa delimitadora."""
    if len_mm is not None:
        return f"{len_mm:.2f} mm"
    if len_px is not None:
        return f"{len_px:.1f} px"
    return "—"


NO_CONDITION_LABEL = "sem grupo"  # bucket pras aquisicoes sem image_label (Annotation) definido


def _condition_of(acq):
    """Label da bandeja/aquisicao (Annotation.image_label) usado como GRUPO
    EXPERIMENTAL/condicao pra agregar estatistica -- ex.: 'verde' vs 'normal'
    num experimento com varias bandejas por condicao. NAO e o label por-ROI
    (esse identifica a semente dentro da bandeja, ver ROIMeasurement.label) --
    e o label da imagem inteira, ja existente e editavel em Annotations."""
    ann = getattr(acq, 'annotation', None)
    label = (ann.image_label if ann else "").strip()
    return label or NO_CONDITION_LABEL


def _agg_stats(values):
    """n/media/desvio-padrao (amostral, ddof=1) de uma lista de numeros --
    desvio padrao so faz sentido com pelo menos 2 valores (None com so 1)."""
    n = len(values)
    if n == 0:
        return None
    mean = sum(values) / n
    std = None
    if n >= 2:
        var = sum((v - mean) ** 2 for v in values) / (n - 1)
        std = var ** 0.5
    return {"n": n, "mean": mean, "std": std}


# ── Previsao do classificador espectral nos ROIs medidos ─────────────────────
_cls_cache = {}   # {path: (mtime, pipeline)}


def _cls_predictor(project):
    """(pipeline, features) do classificador treinado na pagina Machine
    Learning (scikit-learn, ver ml_classifier_train), ou None se o projeto nao
    tem um. Modelo YOLO de classificacao (upload .pt) nao entra aqui."""
    info = (project.model_cls_info or {}) if project else {}
    if not project or not project.model_cls or info.get("algorithm") not in ML_ALGORITHMS:
        return None
    try:
        path = project.model_cls.path
        mtime = os.path.getmtime(path)
    except (OSError, ValueError):
        return None
    cached = _cls_cache.get(path)
    if not cached or cached[0] != mtime:
        import joblib
        cached = (mtime, joblib.load(path))
        _cls_cache[path] = cached
    return cached[1], list(info.get("bands") or [])


def _roi_feature_vector(r, features):
    """Mesmas features do treino (_roi_classifier_dataset): reflectancia por
    banda ("365".."850") e fluorescencia liquida ("F:<canal>"). None se o
    ROI nao tem alguma delas."""
    vals = []
    for f in features:
        v = (((r.fluorescence or {}).get(f[2:]) or {}).get("net") if f.startswith("F:")
             else (r.reflectance or {}).get(f))
        if v is None:
            return None
        vals.append(float(v))
    return vals


def _predict_rois(project, rois):
    """{roi.id: (classe prevista, confianca 0-1 ou None)} -- so ROIs com
    todas as features. Vazio se o projeto nao tem classificador treinado."""
    pred = _cls_predictor(project)
    if not pred:
        return {}
    pipe, features = pred
    ids, X = [], []
    for r in rois:
        vec = _roi_feature_vector(r, features)
        if vec is not None:
            ids.append(r.id)
            X.append(vec)
    if not X:
        return {}
    X = np.array(X, dtype=float)
    labels = pipe.predict(X)
    try:
        conf = list(pipe.predict_proba(X).max(axis=1))
    except (AttributeError, NotImplementedError):   # ex.: SVM sem probability=True
        conf = [None] * len(ids)
    return {i: (str(l), (float(c) if c is not None else None)) for i, l, c in zip(ids, labels, conf)}


def _cls_summary(project):
    info = project.model_cls_info or {}
    return {"algorithm": ML_ALGORITHMS.get(info.get("algorithm"), {}).get("label", info.get("algorithm")),
            "cv_accuracy": info.get("cv_accuracy_mean"), "n_samples": info.get("n_samples"),
            "features": len(info.get("bands") or []),
            "trained_at": (info.get("trained_at") or "")[:16].replace("T", " ")}


def _pred_agreement(rows):
    """Por condicao: quantos ROIs (com previsao) o modelo classificou igual a
    condicao da bandeja -- [{condition, n, hits, pct}]."""
    out = {}
    for r in rows:
        if r.get("pred") is None or r["condition"] == NO_CONDITION_LABEL:
            continue
        d = out.setdefault(r["condition"], {"condition": r["condition"], "n": 0, "hits": 0})
        d["n"] += 1
        d["hits"] += int(r["pred"] == r["condition"])
    for d in out.values():
        d["pct"] = round(100 * d["hits"] / d["n"], 1)
    return sorted(out.values(), key=lambda d: d["condition"])


@login_required
@require_project
def roi_measurements_view(request):
    """Tabela com a medicao de cada ROI (imagem, metodo e numero do ROI
    sempre juntos na mesma linha -- 'linkado', como pedido) do projeto ativo.
    1 linha por ROI: mostra reflectancia (%) quando tinha calibracao no
    momento da medicao, ou bruto (0-255) como fallback quando nao tinha --
    bruto sozinho nao tem valor cientifico (depende de exposicao/intensidade
    de LED, nao e comparavel entre capturas), entao so aparece aqui quando e
    a UNICA informacao disponivel; pra analise tecnica (saturacao etc.) ele
    continua disponivel no export CSV, sempre, ver export_roi_measurements.

    Tambem agrega estatistica (n/media/desvio padrao por banda) por GRUPO
    EXPERIMENTAL -- ver _condition_of/NO_CONDITION_LABEL. Serve pra
    experimentos com varias bandejas/replicatas por condicao (ex.: 4
    bandejas de semente verde vs 4 de semente normal, 25 sementes cada) --
    cada ROI de cada bandeja da MESMA condicao entra na mesma estatistica."""
    project = _get_active_project(request)
    band_list = list(LED_BANDS.keys())
    rois = list(ROIMeasurement.objects.filter(project=project)
                .select_related('acquisition', 'acquisition__annotation')
                .order_by('acquisition__name', 'method', 'index'))
    # canais de fluorescencia presentes nos ROIs do projeto (ordem da 1a vez
    # que aparecem) -- colunas extras na tabela, valor = liquido (sinal - fundo)
    fluor_keys, fluor_label_of = [], {}
    for r in rois:
        labels = _fluor_labels(r.acquisition)
        for k in (r.fluorescence or {}):
            if k not in fluor_label_of:
                fluor_keys.append(k)
                fluor_label_of[k] = labels.get(k, k)
    fluor_by_condition = {}  # {condicao: {canal: [liquido]}}
    predictions = _predict_rois(project, rois)
    rows = []
    conditions_seen = set()
    raw_by_condition = {}    # {condicao: {banda: [valores brutos]}}
    refl_by_condition = {}   # {condicao: {banda: [valores de reflectancia]}}
    for r in rois:
        condition = _condition_of(r.acquisition)
        conditions_seen.add(condition)
        has_refl = bool(r.reflectance)
        rows.append({
            "image": r.acquisition.name or f"acq_{r.acquisition_id}",
            "acq_id": r.acquisition_id,
            "method": r.get_method_display(),
            "method_raw": r.method,
            "index": r.index,
            "label": r.label,
            "condition": condition,
            "area": _fmt_area(r.area_px, r.area_mm2),
            "bbox_w": _fmt_len(r.bbox_width_px, r.bbox_width_mm),
            "bbox_h": _fmt_len(r.bbox_height_px, r.bbox_height_mm),
            "is_reflectance": has_refl,
            "values": [(r.reflectance.get(nm) if has_refl else r.means.get(nm)) for nm in band_list],
            "fluor_values": [(r.fluorescence or {}).get(k, {}).get("net") for k in fluor_keys],
            "pred": predictions.get(r.id, (None, None))[0],
            "pred_conf": predictions.get(r.id, (None, None))[1],
        })
        for k, v in (r.fluorescence or {}).items():
            if v.get("net") is not None:
                fluor_by_condition.setdefault(condition, {}).setdefault(k, []).append(v["net"])

        for nm, v in r.means.items():
            raw_by_condition.setdefault(condition, {}).setdefault(nm, []).append(v)
        for nm, v in r.reflectance.items():
            refl_by_condition.setdefault(condition, {}).setdefault(nm, []).append(v)

    methods = sorted({r.get_method_display() for r in rois})
    conditions = sorted(conditions_seen)

    def _stats_table(by_condition):
        out = []
        for cond in conditions:
            per_band = by_condition.get(cond, {})
            out.append({"condition": cond,
                        "values": [_agg_stats(per_band.get(nm, [])) for nm in band_list]})
        return out

    stats_raw = _stats_table(raw_by_condition)
    stats_refl = _stats_table(refl_by_condition)
    has_any_refl = any(r.reflectance for r in rois)
    stats_fluor = [{"condition": cond,
                    "values": [_agg_stats(fluor_by_condition.get(cond, {}).get(k, [])) for k in fluor_keys]}
                   for cond in conditions] if fluor_keys else []

    return render(request, "pages/roi_measurements.html", {
        "project": project, "bands": band_list, "rows": rows, "total": len(rois),
        "methods": methods, "conditions": conditions,
        "stats_raw": stats_raw, "stats_refl": stats_refl, "has_any_refl": has_any_refl,
        "fluor_cols": [fluor_label_of[k] for k in fluor_keys], "stats_fluor": stats_fluor,
        "cls_info": _cls_summary(project) if predictions else None,
        "pred_agreement": _pred_agreement(rows),
    })


_export_jobs = {}
_export_jobs_lock = threading.Lock()


def _export_job_start(user, filename, work):
    """Roda `work(report)` numa thread e devolve o id do job. `report(frac)`
    atualiza o progresso (0..1); `work` devolve o caminho do arquivo pronto.
    `work` nao pode tocar em request -- tudo que precisa entra por closure."""
    job_id = uuid.uuid4().hex
    job = {"owner": user.id, "progress": 0.0, "done": False, "error": None,
           "path": None, "filename": filename}
    with _export_jobs_lock:
        _export_jobs[job_id] = job

    def report(frac):
        job["progress"] = max(0.0, min(1.0, frac))

    def run():
        try:
            job["path"] = work(report)
            job["progress"] = 1.0
        except Exception as e:
            job["error"] = str(e)
        finally:
            job["done"] = True

    threading.Thread(target=run, daemon=True).start()
    return job_id


def _export_job_for(request, job_id):
    with _export_jobs_lock:
        job = _export_jobs.get(job_id)
    if not job or job["owner"] != request.user.id:
        raise Http404("Exportação não encontrada")
    return job


def _write_temp_file(suffix, write):
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "wb") as fh:
        write(fh)
    return path


@login_required
def export_job_status(request, job_id):
    job = _export_job_for(request, job_id)
    return JsonResponse({"progress": job["progress"], "done": job["done"], "error": job["error"]})


@login_required
def export_job_download(request, job_id):
    job = _export_job_for(request, job_id)
    if not job["done"] or job["error"] or not job["path"]:
        raise Http404("Exportação ainda não está pronta")
    with _export_jobs_lock:
        _export_jobs.pop(job_id, None)
    path = job["path"]
    fh = open(path, "rb")
    try:
        os.unlink(path)  # Linux: o arquivo some do disco, mas o fd aberto continua valendo
        delete_after = False
    except PermissionError:
        delete_after = True  # Windows nao apaga arquivo aberto: apaga depois do download
    response = FileResponse(fh, as_attachment=True, filename=job["filename"])
    if delete_after:
        # roda depois do fechamento do arquivo (que o FileResponse registrou antes)
        response._resource_closers.append(lambda: os.path.exists(path) and os.unlink(path))
    return response


@login_required
def export_roi_measurements(request):
    """Exporta as medicoes por ROI (das aquisicoes selecionadas) em CSV --
    Imagem | Método | ROI | Label | Tipo | <banda>nm... -- mesma ideia da
    planilha de referencia (Imagem | Método | Semente | <bandas>). CSV em vez
    de .xlsx pra nao depender de uma lib nova (openpyxl) so pra isso; abre
    normal no Excel/LibreOffice/pandas. Cada ROI vira 2 linhas (bruto +
    reflectância %) quando tinha calibração no momento da medição -- 1 linha
    (bruto) quando não tinha, igual a tela de Medições por ROI."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    ids = (json.loads(request.body or "{}")).get('ids') or []
    rois = (ROIMeasurement.objects.filter(acquisition_id__in=ids, acquisition__project__in=_visible_projects(request))
            .select_related('acquisition').order_by('acquisition__name', 'method', 'index'))

    band_list = list(LED_BANDS.keys())
    rois = list(rois)
    # canais de fluorescencia: 3 colunas cada (liquido, sinal, fundo), em
    # contagens/s -- repetidas nas linhas bruto/reflectancia do mesmo ROI
    fluor_keys = []
    for r in rois:
        for k in (r.fluorescence or {}):
            if k not in fluor_keys:
                fluor_keys.append(k)
    fluor_header = [f"F {k} {part} (contagens/s)" for k in fluor_keys
                    for part in ("líquido", "sinal", "fundo")]

    def fluor_cells(r):
        out = []
        for k in fluor_keys:
            v = (r.fluorescence or {}).get(k) or {}
            out += [v.get("net", ""), v.get("signal", ""), v.get("background", "")]
        return [("" if x is None else x) for x in out]

    # previsao do classificador espectral (se o projeto tiver um treinado)
    predictions = {}
    for proj in Project.objects.filter(id__in={r.acquisition.project_id for r in rois}):
        predictions.update(_predict_rois(proj, [r for r in rois if r.acquisition.project_id == proj.id]))
    pred_header = ["Previsão (modelo)", "Confiança (%)"] if predictions else []

    def pred_cells(r):
        if not predictions:
            return []
        lbl, conf = predictions.get(r.id, (None, None))
        return [lbl or "", "" if conf is None else round(conf * 100, 1)]

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Imagem", "Método", "ROI", "Label", "Área", "Largura (bbox)", "Altura (bbox)", "Tipo"]
                    + [f"{nm}nm" for nm in band_list] + fluor_header + pred_header)
    for r in rois:
        base = [r.acquisition.name or f"acq_{r.acquisition_id}", r.get_method_display(), r.index, r.label,
                _fmt_area(r.area_px, r.area_mm2), _fmt_len(r.bbox_width_px, r.bbox_width_mm),
                _fmt_len(r.bbox_height_px, r.bbox_height_mm)]
        writer.writerow(base + ["bruto_0-255"] + [r.means.get(nm, "") for nm in band_list] + fluor_cells(r)
                        + pred_cells(r))
        if r.reflectance:
            writer.writerow(base + ["reflectância_%"] + [r.reflectance.get(nm, "") for nm in band_list]
                            + fluor_cells(r) + pred_cells(r))
    text = buf.getvalue()

    def work(report):
        report(0.5)
        path = _write_temp_file(".csv", lambda fh: fh.write(text.encode("utf-8-sig")))
        report(1.0)
        return path
    job_id = _export_job_start(request.user, "roi_espectros.csv", work)
    return JsonResponse({"job": job_id})


@login_required
def annotation_image_label(request, acq_id):
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    acq = _owned_acquisition(request, acq_id)
    if not acq:
        return JsonResponse({"ok": False, "error": "Aquisição não encontrada"}, status=404)
    data = json.loads(request.body or "{}")
    ann, _ = Annotation.objects.get_or_create(acquisition=acq)
    ann.image_label = (data.get('label') or "").strip()
    ann.save()
    return JsonResponse({"ok": True, "label": ann.image_label})


@login_required
def annotation_image_note(request, acq_id):
    """Observação livre da imagem (Annotation.image_note) -- filtro na lista de Annotations."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    acq = _owned_acquisition(request, acq_id)
    if not acq:
        return JsonResponse({"ok": False, "error": "Aquisição não encontrada"}, status=404)
    data = json.loads(request.body or "{}")
    ann, _ = Annotation.objects.get_or_create(acquisition=acq)
    ann.image_note = (data.get('note') or "").strip()
    ann.save(update_fields=["image_note", "updated"])
    return JsonResponse({"ok": True, "note": ann.image_note})


# ── Editor de anotação ────────────────────────────────────────────────────────

@login_required
@require_project
def annotate_view(request, acq_id):
    acq = _owned_acquisition(request, acq_id)
    if not acq:
        raise Http404("Aquisição não encontrada")
    active_project = _get_active_project(request)
    if acq.project_id != active_project.id:
        messages.warning(request, "Essa amostra pertence a outro projeto.")
        return redirect('annotations_list')
    ann, _ = Annotation.objects.get_or_create(acquisition=acq)
    project = acq.project
    siblings = list(project.acquisitions.values_list('id', flat=True)) if project else [acq.id]
    idx = siblings.index(acq.id) if acq.id in siblings else 0
    prev_id = siblings[idx - 1] if idx > 0 else None
    next_id = siblings[idx + 1] if idx < len(siblings) - 1 else None
    models_available = {"seg": bool(project and project.model_seg),
                        "det": bool(project and project.model_det),
                        "cls": bool(project and project.model_cls)}
    # miniaturas das 8 bandas CRUAS (nao normalizadas) -- normalizar
    # reescala/clampa a imagem, o que pode disfarcar saturacao real do
    # sensor; a foto crua e o jeito confiavel de ver isso a olho.
    # miniaturas das 8 bandas: a versao CALIBRADA (calibrated/, 0-255 = 0-100% de
    # reflectancia -- no modo do projeto, media ou pixel a pixel); cai pra crua
    # so na banda que nao tem calibracao
    band_thumbs = []
    for nm in (LED_BANDS if acq.folder else []):
        calibrated = _acquisition_has_calibrated(acq, nm)
        sub = _acquisition_calibrated_subdir(acq) if calibrated else "raw"
        url = _spectral_url(f"{settings.MEDIA_URL}acquisitions/{acq.folder}/{sub}/{nm}nm.png")
        # url = imagem cheia (vira o fundo do canvas ao clicar na miniatura);
        # thumb_url = miniatura JPEG reduzida so pro painel (ver band_image_colored)
        band_thumbs.append({"nm": nm, "color": LED_COLORS[nm], "calibrated": calibrated,
                            "url": url, "thumb_url": url + "?thumb=1"})
    thumbs_calibrated = bool(band_thumbs) and all(b["calibrated"] for b in band_thumbs)
    return render(request, "pages/annotate.html", {
        "acq": acq, "ann": ann,
        "ref_image_url": _acquisition_ref_image_url(acq),
        "ref_is_rgb": bool(acq.folder and _acquisition_rgb_path(acq)),
        "band_thumbs": band_thumbs,
        "fluor_thumbs": _acquisition_fluor_thumbs(acq), "thumbs_calibrated": thumbs_calibrated,
        "refl_mode_label": acq.project.get_refl_mode_display() if acq.project else "",
        "prev_id": prev_id, "next_id": next_id,
        "current": idx + 1, "total": len(siblings),
        "models": models_available,
    })


def _closed_polygon(pts):
    """Vertices de um contorno fechado valido (>=3 pontos, area > 0), sem o
    ponto final repetindo o inicial -- ou None se nao der pra formar uma
    superficie fechada de verdade. YOLO-seg fecha o contorno sozinho, entao
    um poligono degenerado vira linha quebrada no .txt do dataset."""
    try:
        pts = [(float(x), float(y)) for x, y in pts]
    except (TypeError, ValueError):
        return None
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts = pts[:-1]
    if len(pts) < 3:
        return None
    area2 = sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]))
    return pts if area2 != 0 else None


def _keep_closed(shapes, labels):
    """Mantem so os contornos fechados validos (e seus labels, alinhados), e
    devolve quantos foram descartados."""
    labels = labels or [""] * len(shapes)
    kept = [(_closed_polygon(s), l) for s, l in zip(shapes, labels)]
    kept = [(s, l) for s, l in kept if s]
    return [s for s, _ in kept], [l for _, l in kept], len(shapes) - len(kept)


@login_required
def annotation_save(request, acq_id):
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    acq = _owned_acquisition(request, acq_id)
    if not acq:
        return JsonResponse({"ok": False, "error": "Aquisição não encontrada"}, status=404)
    data = json.loads(request.body or "{}")
    boxes = data.get('boxes', [])
    labels = data.get('labels', [""] * len(boxes))
    ellipses = data.get('ellipses', [])
    ellipse_labels = data.get('ellipse_labels', [""] * len(ellipses))
    polygons = data.get('polygons', [])
    poly_labels = data.get('poly_labels', [""] * len(polygons))
    points = data.get('points', [])
    point_labels = data.get('point_labels', [""] * len(points))
    ellipses, ellipse_labels, n_bad_ell = _keep_closed(ellipses, ellipse_labels)
    polygons, poly_labels, n_bad_poly = _keep_closed(polygons, poly_labels)
    ann, _ = Annotation.objects.get_or_create(acquisition=acq)
    ann.boxes, ann.labels = boxes, labels
    ann.ellipses, ann.ellipse_labels = ellipses, ellipse_labels
    ann.polygons, ann.poly_labels = polygons, poly_labels
    ann.points, ann.point_labels = points, point_labels
    if 'image_label' in data:
        ann.image_label = (data.get('image_label') or "").strip()
    ann.save()
    return JsonResponse({"ok": True, "saved": len(boxes),
                         "n_ellipses": len(ellipses), "n_polygons": len(polygons), "n_points": len(points),
                         "descartados": n_bad_ell + n_bad_poly})


# ── Exportacao ────────────────────────────────────────────────────────────────
# (export_yolo_boxes/export_yolo_seg antigos, que so devolviam JSON cru sem
# imagem, foram substituidos por ml_dataset_export -- ver Machine Learning --
# que gera o .zip completo pronto pra treinar.)

@login_required
def export_classification(request):
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    ids = (json.loads(request.body or "{}")).get('ids') or []
    label_map = {}
    samples = []
    anns = (Annotation.objects.filter(acquisition_id__in=ids, acquisition__project__in=_visible_projects(request))
            .select_related('acquisition').order_by('acquisition_id'))
    for a in anns:
        img_label = (a.image_label or "").strip()
        if not img_label:
            continue
        if img_label not in label_map:
            label_map[img_label] = len(label_map)
        samples.append({"id": a.acquisition.id, "name": a.acquisition.name or f"acq_{a.acquisition.id}",
                        "label": img_label, "class_id": label_map[img_label]})
    output = {"label_map": label_map,
             "acquisitions": {s["name"]: s["id"] for s in samples},
             "annotations": {s["name"]: s["class_id"] for s in samples}}
    text = json.dumps(output, indent=2, ensure_ascii=False)

    def work(report):
        report(0.5)
        path = _write_temp_file(".json", lambda fh: fh.write(text.encode("utf-8")))
        report(1.0)
        return path
    job_id = _export_job_start(request.user, "classification_annotations.json", work)
    return JsonResponse({"job": job_id})


# ── Export de amostras (pra treinar classificação fora do Pi) ─────────────────
# O Pi só EMPACOTA o que já existe em disco: uma pasta por imagem com as 8
# bandas calibradas (calibrated/), o rgb.png e um anotacoes.json com os
# contornos agrupados por amostra. Recorte, máscara, margem, tamanho etc. ficam
# pra pipeline de classificação no PC -- gerar recortes aqui (8 bandas em float
# por semente) dava ~10 MB por bandeja e travaria o Pi em exports grandes.
_UNSAFE_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
SHAPE_ORDER = ("polygon", "ellipse", "box", "point")   # prioridade da label da AMOSTRA

# notebook de EXEMPLO que vai junto no zip: mostra como ler as bandas e o
# anotacoes.json, montar o DataFrame (1 linha por amostra) e recortar as amostras --
# ponto de partida pra analise/treino que o usuario faz na pasta dele
SAMPLES_NOTEBOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "export_kit", "exemplo_manipulacao_imagens.ipynb")
# bibliotecas minimas pra quem recebe o zip (pip install -r requirements.txt)
SAMPLES_REQUIREMENTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "export_kit", "requirements.txt")

SAMPLES_README = """Amostras -- SpectralCrops
=========================

anotacoes.json             ÍNDICE ÚNICO de tudo: projetos, imagens, caminhos e amostras.
exemplo_manipulacao_imagens.ipynb
                           EXEMPLO de como ler as bandas e o anotacoes.json: monta um
                           DataFrame com uma linha por amostra (label, bandeja, projeto,
                           observação, contornos e reflectância média em cada banda),
                           salva amostras_dataframe.csv e recorta as amostras pra CNN.
                           Abra no Jupyter/VS Code dentro desta pasta.
requirements.txt           bibliotecas mínimas pra trabalhar com os dados e o notebook:
                             pip install -r requirements.txt
<projeto>/<imagem>/        uma pasta por imagem (bandeja), agrupadas por projeto:
  365nm.png ... 850nm.png  as 8 bandas CALIBRADAS com as referências 100%/0%, PNG 1 canal
                           (cinza) 8 bits: reflectância = valor do pixel / 255
                           (0 = 0%, 255 = 100%). Cada pixel é cortado em 100%.
  <nm>nm_cru.png           só quando uma banda NÃO tem calibração confiável no projeto:
                           a foto crua (8 bits) no lugar dela.
  rgb.png                  composição 660/520/460 nm, só pra visualização.
  fluorescencia/<canal>.npy  FLUORESCÊNCIA (só se a rotina tinha etapas com filtro): float32,
                           contagens por segundo acima do escuro -- o valor MEDIDO, comparável
                           entre imagens (não depende da exposição). Ler com numpy.load.
                           Canal = "<LED>_F<corte do filtro>", ex.: 365_F650 = LED 365 nm,
                           filtro passa-alta de 650 nm. Não tem fundo descontado.
  fluorescencia/<canal>.png  a mesma imagem pra olhar: 8 bits, 0 = 0 e 255 = escala do canal
                           (escala_exibicao, a mesma em todas as imagens do projeto).

anotacoes.json -- todos os caminhos são RELATIVOS a esta pasta:
  exportado_em, bandas_nm, reflectancia_escala (255)
  projetos: {{id: nome, modo_calibracao ("mean" = média da região | "pixel" = pixel a
             pixel), observacao_parametrizacao}}
  imagens: lista --
    imagem, aquisicao_id, projeto_id, capturada_em, rotulo_imagem, observacao,
    largura, altura
    pasta, rgb, bandas {{nm: caminho}}
    calibracao: "captura" (calibrada na captura) ou "atual" (aquisição antiga,
                calibrada agora com a calibração atual do projeto)
    bandas_calibradas / bandas_cruas: quais bandas (nm) saíram em reflectância e
                                      quais foram cruas por falta de calibração
    fluorescencia: {{canal: {{rotulo, npy, png, escala_exibicao (contagens/s = 255 no png),
                   led_nm, filtro, exposicao_ms}}}}  -- vazio sem etapas de fluorescência
    amostras: lista, numerada em linhas (de cima pra baixo, esquerda pra direita).
      Cada amostra junta os contornos que caem na mesma semente (o centro de um
      dentro do outro): ex. o box, o ponto e o polígono da semente 1.
      label: da amostra = label do 1º contorno com label (polígono > elipse >
             box > ponto); sem nenhuma, o rótulo da imagem; sem os dois, "".
      contornos: um por forma desenhada --
        tipo: polygon | ellipse | box | point
        indice: número dessa forma na lista do Annotate (1, 2, ...)
        label + label_origem: "amostra" (categoria da forma) ou "imagem" (rótulo 🏷)
        polygon/ellipse: pontos [[x, y], ...]  -> máscara: cv2.fillPoly
        box: [x1, y1, x2, y2]                  point: [x, y]

Coordenadas em pixels da imagem (iguais em todas as bandas).

Treino x validação: divida por BANDEJA (aquisicao_id), não por amostra -- sementes
da mesma bandeja compartilham luz, lote e posição, e cair dos dois lados infla a
acurácia de validação.

Exportado: {n_images} imagem(ns) de {n_projects} projeto(s), {n_samples} amostra(s),
{n_contours} contorno(s).
Labels das amostras:
{counts}
"""


def _safe_name(text, fallback):
    text = _UNSAFE_NAME_RE.sub("_", (text or "").strip()).strip(" .")
    return text or fallback


def _group_samples(ann):
    """Agrupa os contornos que caem na mesma semente: dois contornos são da
    mesma amostra quando o centro de um está dentro do outro (box, elipse e
    polígono); um ponto entra na menor forma que o contém. Só geometria
    vetorial (pointPolygonTest), sem rasterizar nada -- barato no Pi."""
    img_label = (ann.image_label or "").strip()
    shapes = []

    def add(kind, items, labels, to_contour):
        labels = list(labels or [])
        for i, geom in enumerate(items or []):
            lbl = (labels[i] if i < len(labels) else "") or ""
            lbl = lbl.strip()
            c = to_contour(geom)
            if c is None:
                continue
            shapes.append({"kind": kind, "idx": i, "geom": geom, "label": lbl, "contour": c})

    def poly_c(pts):
        pts = _closed_polygon(pts)
        return np.array(pts, dtype=np.float32) if pts else None

    def box_c(b):
        x1, y1, x2, y2 = (float(v) for v in b)
        return np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.float32)

    add("polygon", ann.polygons, ann.poly_labels, poly_c)
    add("ellipse", ann.ellipses, ann.ellipse_labels, poly_c)
    add("box", ann.boxes, ann.labels, box_c)
    add("point", ann.points, ann.point_labels, lambda p: np.array([[float(p[0]), float(p[1])]], dtype=np.float32))

    for s in shapes:
        c = s["contour"]
        m = cv2.moments(c) if len(c) >= 3 else None
        s["center"] = ((m["m10"] / m["m00"], m["m01"] / m["m00"]) if m and m["m00"]
                       else (float(c[:, 0].mean()), float(c[:, 1].mean())))
        s["area"] = abs(cv2.contourArea(c)) if len(c) >= 3 else 0.0

    parent = list(range(len(shapes)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def inside(pt, s):
        return len(s["contour"]) >= 3 and cv2.pointPolygonTest(s["contour"], pt, False) >= 0

    areas = [i for i, s in enumerate(shapes) if s["kind"] != "point"]
    for a in areas:
        for b in areas:
            if a < b and (inside(shapes[a]["center"], shapes[b]) or inside(shapes[b]["center"], shapes[a])):
                parent[find(a)] = find(b)
    for i, s in enumerate(shapes):
        if s["kind"] == "point":
            hosts = [j for j in areas if inside(s["center"], shapes[j])]
            if hosts:
                parent[find(i)] = find(min(hosts, key=lambda j: shapes[j]["area"]))

    groups = {}
    for i in range(len(shapes)):
        groups.setdefault(find(i), []).append(shapes[i])
    groups = list(groups.values())
    if not groups:
        return []

    # numeração em linhas (cima -> baixo, esquerda -> direita), pelo centro do grupo
    def gcenter(g):
        main = max(g, key=lambda s: s["area"])
        return main["center"]

    def gheight(g):
        ys = np.concatenate([s["contour"][:, 1] for s in g])
        return float(ys.max() - ys.min())

    tol = max(10.0, sorted(gheight(g) for g in groups)[len(groups) // 2] / 2)
    groups.sort(key=lambda g: gcenter(g)[1])
    rows, current = [], []
    for g in groups:
        if current and abs(gcenter(g)[1] - gcenter(current[0])[1]) > tol:
            rows.append(current)
            current = []
        current.append(g)
    rows.append(current)
    ordered = [g for row in rows for g in sorted(row, key=lambda g: gcenter(g)[0])]

    samples = []
    for n, g in enumerate(ordered, start=1):
        g.sort(key=lambda s: (SHAPE_ORDER.index(s["kind"]), s["idx"]))
        own = next((s["label"] for s in g if s["label"]), "")
        contours = []
        for s in g:
            geom = s["geom"]
            if s["kind"] in ("polygon", "ellipse"):
                geom = [[int(round(x)), int(round(y))] for x, y in _closed_polygon(geom)]
            elif s["kind"] == "box":
                geom = [int(round(v)) for v in geom]
            else:
                geom = [int(round(geom[0])), int(round(geom[1]))]
            contours.append({"tipo": s["kind"], "indice": s["idx"] + 1,
                             "label": s["label"] or img_label,
                             "label_origem": "amostra" if s["label"] else ("imagem" if img_label else None),
                             ("pontos" if s["kind"] in ("polygon", "ellipse") else
                              "caixa" if s["kind"] == "box" else "ponto"): geom})
        samples.append({"amostra": n, "label": own or img_label,
                        "label_origem": "amostra" if own else ("imagem" if img_label else None),
                        "contornos": contours})
    return samples


@login_required
def export_samples(request):
    """Exporta as imagens selecionadas pra treinar classificação: uma pasta por
    imagem (agrupadas por projeto) com as 8 bandas calibradas + rgb.png, e UM
    anotacoes.json na raiz indexando tudo (projetos, imagens, caminhos relativos,
    observações e as amostras com contornos e labels). Só copia arquivos que já
    existem e monta o JSON -- o recorte fica pra pipeline no PC. Ver SAMPLES_README."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    ids = (json.loads(request.body or "{}")).get('ids') or []
    anns = [a for a in Annotation.objects.filter(acquisition_id__in=ids,
                                                 acquisition__project__in=_visible_projects(request))
            .select_related('acquisition', 'acquisition__project').order_by('acquisition__created')
            if a.acquisition.folder and (a.polygons or a.ellipses or a.boxes or a.points)]
    if not anns:
        return JsonResponse({"error": "Nenhuma das imagens selecionadas tem anotação."}, status=400)
    # calibração, projetos e agrupamento aqui (thread do request): o job em segundo plano só lê arquivos
    calib, projects = {}, {}
    for a in anns:
        proj = a.acquisition.project
        if proj.id not in calib:
            refl = ReflectanceCalibration.objects.filter(project=proj).first()
            refl0 = ReflectanceZeroCalibration.objects.filter(project=proj).first()
            calib[proj.id] = (refl, refl0, _project_pixcal(proj, refl, refl0)) if (refl and refl0) else None
            projects[proj.id] = {"nome": proj.name, "modo_calibracao": proj.refl_mode,
                                 "observacao_parametrizacao": proj.param_note or "",
                                 "_pasta": _safe_name(proj.name, f"projeto_{proj.id}")}
    # escala fixa dos canais (garante PNGs coerentes antes de copiar)
    fluor_scales = {}
    for a in anns:
        proj = a.acquisition.project
        if proj.id not in fluor_scales:
            _ensure_fluor_scales(proj)
            fluor_scales[proj.id] = dict(proj.fluor_scale or {})
    jobs, used = [], set()
    for a in anns:
        acq = a.acquisition
        folder = f"{projects[acq.project_id]['_pasta']}/{_safe_name(acq.name, f'acq_{acq.id}')}"
        if folder in used:
            folder = f"{folder}_{acq.id}"
        used.add(folder)
        jobs.append((acq, folder, a.image_label or "", a.image_note or "", _group_samples(a), calib.get(acq.project_id)))

    def work(report):
        counts, n_samples, n_contours, images = {}, 0, 0, []

        def write(fh):
            nonlocal n_samples, n_contours
            with zipfile.ZipFile(fh, "w", zipfile.ZIP_STORED) as zf:   # PNG já é comprimido: sem gastar CPU do Pi
                for k, (acq, folder, img_label, note, samples, cal) in enumerate(jobs):
                    base = os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder)
                    # Bandas calibradas = a calibrated/ salva na captura (0-255 = 0-100%,
                    # cada pixel cortado em 100%: o branco de referência é o teto).
                    # Sempre 1 canal cinza: a câmera grava em BGR (canais levemente
                    # diferentes) e o app usa o cinza. Aquisição antiga sem calibrated/:
                    # calcula da foto crua com a calibração atual do projeto.
                    bands, bands_ok, bands_raw, size = {}, [], [], None
                    calib_source = "captura"
                    for nm in LED_BANDS:
                        cal_path = _acquisition_calibrated_path(acq, nm)
                        norm = cv2.imread(cal_path, cv2.IMREAD_GRAYSCALE) if cal_path else None
                        if norm is None:
                            raw = cv2.imread(os.path.join(base, "raw", f"{nm}nm.png"), cv2.IMREAD_GRAYSCALE)
                            if raw is None:
                                continue
                            norm = (_normalize_band(raw, nm, cal[0], cal[1], cal[2])
                                    if cal and cal[1].means.get(nm) is not None else None)
                            if norm is None:   # sem calibração confiável: vai a foto crua
                                bands[nm] = f"{folder}/{nm}nm_cru.png"
                                zf.writestr(bands[nm], _png_bytes(raw))
                                bands_raw.append(int(nm))
                                size = size or (raw.shape[1], raw.shape[0])
                                continue
                            calib_source = "atual"
                        bands[nm] = f"{folder}/{nm}nm.png"
                        zf.writestr(bands[nm], _png_bytes(norm))
                        bands_ok.append(int(nm))
                        size = size or (norm.shape[1], norm.shape[0])
                    rgb_path = _acquisition_rgb_path(acq)
                    if rgb_path:
                        zf.write(rgb_path, f"{folder}/rgb.png")
                    fluo = {}
                    for meta in (acq.fluorescence or []):
                        key = meta.get("key")
                        npy = os.path.join(base, FLUOR_DIR, f"{key}.npy")
                        if not key or not os.path.exists(npy):
                            continue
                        entry = {"rotulo": _fluor_label(meta), "npy": f"{folder}/fluorescencia/{key}.npy",
                                 "png": None, "escala_exibicao": fluor_scales.get(acq.project_id, {}).get(key),
                                 "led_nm": int(meta["led"]), "filtro": meta.get("filter_name"),
                                 "exposicao_ms": meta.get("exposure_ms")}
                        zf.write(npy, entry["npy"])
                        png = os.path.join(base, FLUOR_DIR, f"{key}.png")
                        if os.path.exists(png):
                            entry["png"] = f"{folder}/fluorescencia/{key}.png"
                            zf.write(png, entry["png"])
                        fluo[key] = entry
                    images.append({
                        "imagem": acq.name or f"acq_{acq.id}", "aquisicao_id": acq.id, "projeto_id": acq.project_id,
                        "capturada_em": acq.created.strftime("%Y-%m-%d %H:%M:%S"),
                        "rotulo_imagem": img_label, "observacao": note,
                        "largura": size[0] if size else None, "altura": size[1] if size else None,
                        "pasta": folder, "rgb": f"{folder}/rgb.png" if rgb_path else None, "bandas": bands,
                        "fluorescencia": fluo,
                        "calibracao": calib_source if bands_ok else None,
                        "bandas_calibradas": bands_ok, "bandas_cruas": bands_raw,
                        "amostras": samples})
                    for smp in samples:
                        counts[smp["label"] or "(sem label)"] = counts.get(smp["label"] or "(sem label)", 0) + 1
                        n_contours += len(smp["contornos"])
                    n_samples += len(samples)
                    report(0.95 * (k + 1) / len(jobs))
                index = {"exportado_em": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                         "bandas_nm": [int(nm) for nm in LED_BANDS], "reflectancia_escala": 255,
                         "fluorescencia_unidade": "contagens/s acima do escuro (float32, .npy)",
                         "projetos": {str(pid): {k: v for k, v in p.items() if not k.startswith("_")}
                                      for pid, p in projects.items()},
                         "imagens": images}
                zf.writestr("anotacoes.json", json.dumps(index, ensure_ascii=False, indent=2))
                count_lines = "\n".join(f"  {c}: {n}" for c, n in sorted(counts.items()))
                zf.writestr("LEIA-ME.txt", SAMPLES_README.format(
                    n_images=len(jobs), n_projects=len(projects), n_samples=n_samples,
                    n_contours=n_contours, counts=count_lines))
                for extra in (SAMPLES_NOTEBOOK, SAMPLES_REQUIREMENTS):
                    if os.path.exists(extra):
                        zf.write(extra, os.path.basename(extra))
        return _write_temp_file(".zip", write)

    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    job_id = _export_job_start(request.user, f"amostras_{stamp}.zip", work)
    return JsonResponse({"job": job_id})


def _png_bytes(img):
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise ValueError("falha ao codificar PNG")
    return buf.tobytes()


# ── Segmentação/deteção/classificação automática ──────────────────────────────

def _otsu_contour_from_crop(crop_gray, min_area):
    """Melhor contorno de Otsu (normal ou invertido) dentro de um recorte."""
    blur = cv2.GaussianBlur(crop_gray, (5, 5), 0)
    _, thresh_norm = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    thresh_inv = cv2.bitwise_not(thresh_norm)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    thresh_norm = cv2.morphologyEx(thresh_norm, cv2.MORPH_CLOSE, k)
    thresh_inv = cv2.morphologyEx(thresh_inv, cv2.MORPH_CLOSE, k)

    def best(thresh):
        contours, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        if not contours:
            return None
        c = max(contours, key=cv2.contourArea)
        return c if cv2.contourArea(c) >= min_area else None

    c_norm, c_inv = best(thresh_norm), best(thresh_inv)
    if c_norm is None and c_inv is None:
        return None
    if c_norm is None:
        return c_inv
    if c_inv is None:
        return c_norm
    return c_norm if cv2.contourArea(c_norm) >= cv2.contourArea(c_inv) else c_inv


def _contour_from_box(img, x1, y1, x2, y2):
    h, w = img.shape[:2]
    cx1, cy1 = max(0, x1), max(0, y1)
    cx2, cy2 = min(w, x2), min(h, y2)
    if cx2 <= cx1 or cy2 <= cy1:
        return None
    crop = img[cy1:cy2, cx1:cx2]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    c = _otsu_contour_from_crop(gray, (cx2 - cx1) * (cy2 - cy1) * 0.15)
    if c is None:
        return None
    epsilon = 0.008 * cv2.arcLength(c, True)
    approx = cv2.approxPolyDP(c, epsilon, True)
    pts = approx.reshape(-1, 2)
    if len(pts) < 8:
        raw = c.reshape(-1, 2)
        step = max(1, len(raw) // 40)
        pts = raw[::step]
    if len(pts) < 8:
        return None
    pts = pts + np.array([cx1, cy1], dtype=np.int32)
    return pts.tolist()


@login_required
def auto_segment_otsu(request, acq_id):
    acq = _owned_acquisition(request, acq_id)
    if not acq:
        return JsonResponse({"error": "imagem não encontrada"}, status=404)
    img = _load_ref_image(acq)
    if img is None:
        return JsonResponse({"error": "imagem não encontrada"}, status=404)
    try:
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        _, thresh = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
        thresh = cv2.bitwise_not(thresh)
        kernel = np.ones((3, 3), np.uint8)
        opening = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, kernel, iterations=2)
        contours, _ = cv2.findContours(opening, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        img_h, img_w = gray.shape[:2]
        img_area = img_h * img_w
        min_area, max_area = img_area * 0.0005, img_area * 0.08
        valid = [c for c in contours if min_area <= cv2.contourArea(c) <= max_area]
        if not valid:
            return JsonResponse({"polygons": [], "count": 0})

        heights = sorted([cv2.boundingRect(c)[3] for c in valid])
        median_h = heights[len(heights) // 2]
        tolerance_y = max(10, median_h // 2)
        valid.sort(key=lambda c: cv2.boundingRect(c)[1])
        rows, current = [], []
        for c in valid:
            y = cv2.boundingRect(c)[1]
            if not current or abs(y - cv2.boundingRect(current[0])[1]) <= tolerance_y:
                current.append(c)
            else:
                rows.append(current); current = [c]
        if current:
            rows.append(current)
        sorted_contours = []
        for row in rows:
            row.sort(key=lambda c: cv2.boundingRect(c)[0])
            sorted_contours.extend(row)

        polygons = []
        for c in sorted_contours:
            epsilon = 0.008 * cv2.arcLength(c, True)
            approx = cv2.approxPolyDP(c, epsilon, True)
            pts = approx.reshape(-1, 2).tolist()
            if len(pts) < 8:
                raw = c.reshape(-1, 2)
                step = max(1, len(raw) // 40)
                pts = raw[::step].tolist()
            if len(pts) >= 4:
                polygons.append(pts)
        return JsonResponse({"polygons": polygons, "count": len(polygons)})
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@login_required
def auto_polygon_from_boxes(request, acq_id):
    """Gera poligonos a partir das boxes existentes via Otsu (equivalente ao
    auto_annotate.py do app original, mas sob demanda por aquisicao)."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    acq = _owned_acquisition(request, acq_id)
    if not acq:
        return JsonResponse({"error": "imagem não encontrada"}, status=404)
    img = _load_ref_image(acq)
    if img is None:
        return JsonResponse({"error": "imagem não encontrada"}, status=404)
    data = json.loads(request.body or "{}")
    boxes = data.get('boxes') or []
    labels = data.get('labels') or [""] * len(boxes)
    if not boxes:
        return JsonResponse({"error": "Sem boxes pra converter."}, status=400)
    new_polys, new_labels = [], []
    for (x1, y1, x2, y2), lbl in zip(boxes, labels):
        pts = _contour_from_box(img, x1, y1, x2, y2)
        if pts:
            new_polys.append(pts)
            new_labels.append(lbl)
    return JsonResponse({"polygons": new_polys, "poly_labels": new_labels, "count": len(new_polys)})


# ── SAM (Spectral Angle Mapper) ────────────────────────────────────────────────
# Mesmo pipeline do "SAM Orgânico" do notebook de comparação de métodos
# (Projeto Spectronon e Resonon / 002 - Comparação Final / main.ipynb), com o
# espectro de cada pixel = as 8 bandas dos LEDs em reflectância. A referência é
# a média dos pixels dentro dos polígonos/elipses que o usuário já desenhou.
# Ajustes medidos em 16 aquisições de soja anotadas à mão (400 sementes, 1
# polígono de referência por vez): o pipeline puro do notebook acertava 358 e
# dava 62 falsos positivos; com os ajustes abaixo, 381 e 3.
#  - SAM_MIN_BRIGHTNESS: pixel escuro demais (fundo fora da bandeja) tem
#    "espectro" quase só ruído e ângulo aleatório -- fica de fora antes do Otsu.
#  - watershed só nas manchas grandes demais pra ser uma semente (SAM_SPLIT_AREA),
#    sobre a distância até a borda; o do notebook (sobre a imagem colorida)
#    picotava sementes com manchas escuras.
#  - SAM_MIN_SOLIDITY descarta faixas finas da borda da bandeja.
SAM_MIN_BRIGHTNESS = 0.7   # norma do espectro do pixel >= 70% da norma da referência
SAM_SPLIT_AREA = 1.6       # mancha > 1,6x a área da referência: tenta separar sementes encostadas
SAM_AREA_RANGE = (0.3, 2.5)  # área aceita, em múltiplos da área média da referência
SAM_MIN_SOLIDITY = 0.75    # área / área do envoltório convexo


def _reflectance_cube(acq, project):
    """(H, W, n_bandas) float32 em reflectância 0-1, a partir das fotos CRUAS
    (mesmo motivo de roi_measurement_compute: calibrated/ já é calibrada). None
    sem calibração 100%/0% ou sem fotos. Bandas com faixa branco-escuro curta
    demais (MIN_REFLECTANCE_RANGE) ficam de fora."""
    refl = ReflectanceCalibration.objects.filter(project=project).first()
    refl0 = ReflectanceZeroCalibration.objects.filter(project=project).first()
    if not (refl and refl0 and acq.folder):
        return None
    pixcal = _project_pixcal(project, refl, refl0)
    chans = []
    for nm in LED_BANDS:
        white, dark = refl.means.get(nm), refl0.means.get(nm)
        if white is None or dark is None or (white - dark) < MIN_REFLECTANCE_RANGE:
            continue
        path = os.path.join(settings.MEDIA_ROOT, "acquisitions", acq.folder, "raw", f"{nm}nm.png")
        gray = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if gray is None:
            continue
        if pixcal:   # modo pixel a pixel: pixel sem calibracao confiavel (NaN) vira 0
            rmap = _reflectance_map(gray, nm, pixcal)
            if rmap is not None:
                chans.append(np.nan_to_num(rmap, nan=0.0))
        else:
            chans.append((gray.astype(np.float32) - dark) / (white - dark))
    if len(chans) < 3 or len({c.shape for c in chans}) != 1:
        return None
    # SEM o teto de 100% de proposito: o SAM so acha CONTORNOS (os numeros da
    # semente saem depois, no Calcular ROIs, ja com o teto). Testado: com o teto,
    # o espectro achatado em 730 nm derrubava o SAM de 383 pra 370 de 400 sementes.
    return np.stack(chans, axis=2)


def _otsu_on_values(values):
    """Limiar de Otsu sobre valores contínuos (escala até o percentil 99, como no notebook)."""
    vmax = float(np.percentile(values, 99)) + 1e-9
    u8 = np.clip(values / vmax * 255, 0, 255).astype(np.uint8).reshape(-1, 1)
    t, _ = cv2.threshold(u8, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return t / 255.0 * vmax


def _split_touching(contour, ref_area):
    """Separa uma mancha grande (sementes encostadas) com watershed sobre a
    distância até a borda, semeado nos picos dessa distância."""
    min_dist = max(3, int(ref_area ** 0.5 * 0.45))
    x, y, bw, bh = cv2.boundingRect(contour)
    comp = np.zeros((bh + 2, bw + 2), np.uint8)
    cv2.drawContours(comp, [contour - [x - 1, y - 1]], -1, 255, -1)
    dist = cv2.distanceTransform(comp, cv2.DIST_L2, 5)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * min_dist + 1, 2 * min_dist + 1))
    cand = np.argwhere((dist == cv2.dilate(dist, k)) & (comp > 0) & (dist > 0.3 * min_dist))
    peaks = []
    for py, px in sorted(cand.tolist(), key=lambda p: -dist[p[0], p[1]]):
        if all((px - qx) ** 2 + (py - qy) ** 2 >= min_dist ** 2 for qx, qy in peaks):
            peaks.append((px, py))
    if len(peaks) < 2:
        return [contour]
    markers = np.zeros(comp.shape, np.int32)
    markers[comp == 0] = 1
    for i, (px, py) in enumerate(peaks):
        cv2.circle(markers, (px, py), 2, i + 2, -1)
    relief = (255 - cv2.normalize(dist, None, 0, 255, cv2.NORM_MINMAX)).astype(np.uint8)
    markers = cv2.watershed(cv2.cvtColor(relief, cv2.COLOR_GRAY2BGR), markers)
    parts = []
    for i in range(len(peaks)):
        reg = ((markers == i + 2) & (comp > 0)).astype(np.uint8) * 255
        reg = cv2.morphologyEx(reg, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        cs, _ = cv2.findContours(reg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if cs:
            parts.append(max(cs, key=cv2.contourArea) + [x - 1, y - 1])
    return parts


def _sort_rows(contours):
    """Ordena em linhas (de cima pra baixo) e, dentro da linha, da esquerda pra direita."""
    if not contours:
        return []
    heights = sorted(cv2.boundingRect(c)[3] for c in contours)
    tol = max(10, heights[len(heights) // 2] // 2)
    rows, current = [], []
    for c in sorted(contours, key=lambda c: cv2.boundingRect(c)[1]):
        if not current or abs(cv2.boundingRect(c)[1] - cv2.boundingRect(current[0])[1]) <= tol:
            current.append(c)
        else:
            rows.append(current)
            current = [c]
    rows.append(current)
    return [c for row in rows for c in sorted(row, key=lambda c: cv2.boundingRect(c)[0])]


@login_required
def auto_segment_sam(request, acq_id):
    """Segmentação por SAM a partir de um ou mais contornos de referência
    (polígonos/elipses já desenhados). Devolve só os contornos NOVOS -- o que
    cair em cima de uma forma já existente é descartado, então a referência
    desenhada à mão fica como está e rodar de novo não duplica nada."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    acq = _owned_acquisition(request, acq_id)
    if not acq:
        return JsonResponse({"error": "imagem não encontrada"}, status=404)
    data = json.loads(request.body or "{}")
    refs = [p for p in (data.get('polygons') or []) + (data.get('ellipses') or []) if len(p) >= 3]
    if not refs:
        return JsonResponse({"error": "Desenhe pelo menos um polígono ou elipse fechado em volta de uma "
                                      "amostra pra servir de referência."}, status=400)
    cube = _reflectance_cube(acq, acq.project)
    if cube is None:
        return JsonResponse({"error": "O SAM usa a reflectância das 8 bandas: precisa da calibração de "
                                      "reflectância 100% e 0% do projeto e das fotos cruas da aquisição."}, status=409)
    try:
        h, w = cube.shape[:2]
        ref_polys = [np.array(p, dtype=np.int32) for p in refs]
        ref_mask = np.zeros((h, w), np.uint8)
        cv2.fillPoly(ref_mask, ref_polys, 255)
        ref_pixels = cube[ref_mask > 0]
        if len(ref_pixels) < 10:
            return JsonResponse({"error": "A referência ficou pequena demais (ou fora da imagem)."}, status=400)
        ref = ref_pixels.mean(axis=0)
        ref_area = float(np.mean([abs(cv2.contourArea(p)) for p in ref_polys]))

        ref_norm = float(np.linalg.norm(ref)) + 1e-12
        px_norm = np.linalg.norm(cube, axis=2)
        angles = np.degrees(np.arccos(np.clip((cube @ ref) / (px_norm * ref_norm + 1e-12), -1, 1)))
        bright = px_norm > SAM_MIN_BRIGHTNESS * ref_norm
        if bright.sum() < 100:
            return JsonResponse({"polygons": [], "count": 0, "threshold_deg": None})
        threshold = _otsu_on_values(angles[bright])

        mask = (bright & (angles < threshold)).astype(np.uint8) * 255
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8), iterations=2)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8), iterations=2)
        blobs, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)  # externo = sem buracos

        lo, hi = SAM_AREA_RANGE[0] * ref_area, SAM_AREA_RANGE[1] * ref_area
        found = []
        for blob in blobs:
            area = cv2.contourArea(blob)
            if area < lo:
                continue
            for c in (_split_touching(blob, ref_area) if area > SAM_SPLIT_AREA * ref_area else [blob]):
                a = cv2.contourArea(c)
                hull_a = cv2.contourArea(cv2.convexHull(c))
                if lo < a < hi and hull_a and a / hull_a >= SAM_MIN_SOLIDITY:
                    found.append(c)

        def overlaps_existing(c):
            m = cv2.moments(c)
            if not m["m00"]:
                return True
            cx, cy = m["m10"] / m["m00"], m["m01"] / m["m00"]
            return any(cv2.pointPolygonTest(p, (cx, cy), False) >= 0 for p in ref_polys)

        polygons = []
        for c in _sort_rows([c for c in found if not overlaps_existing(c)]):
            approx = cv2.approxPolyDP(c, 0.008 * cv2.arcLength(c, True), True).reshape(-1, 2)
            if len(approx) < 8:
                raw = c.reshape(-1, 2)
                approx = raw[::max(1, len(raw) // 40)]
            if len(approx) >= 4:
                polygons.append(approx.tolist())
        return JsonResponse({"polygons": polygons, "count": len(polygons),
                             "threshold_deg": round(float(threshold), 2), "n_refs": len(refs)})
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@login_required
def auto_segment_det(request, acq_id):
    acq = _owned_acquisition(request, acq_id)
    if not acq:
        return JsonResponse({"error": "imagem não encontrada"}, status=404)
    project = acq.project
    if not project or not project.model_det:
        return JsonResponse({"error": "Modelo de detecção não configurado."}, status=404)
    img = _load_ref_image(acq)
    if img is None:
        return JsonResponse({"error": "imagem não encontrada"}, status=404)
    try:
        from ultralytics import YOLO
    except ImportError:
        return JsonResponse({"error": "ultralytics não está instalado neste servidor (pip install ultralytics)."}, status=500)
    try:
        results = YOLO(project.model_det.path)(img, verbose=False)[0]
        dets = [tuple(int(v) for v in xyxy) for xyxy in results.boxes.xyxy.cpu().numpy().astype(int)]

        heights = sorted([(y2 - y1) for x1, y1, x2, y2 in dets]) if dets else [1]
        median_h = heights[len(heights) // 2]
        tolerance_y = max(10, median_h // 2)
        dets.sort(key=lambda d: d[1])
        rows, cur = [], []
        for d in dets:
            if not cur or abs(d[1] - cur[0][1]) <= tolerance_y:
                cur.append(d)
            else:
                rows.append(cur); cur = [d]
        if cur:
            rows.append(cur)
        sorted_dets = []
        for row in rows:
            row.sort(key=lambda d: d[0])
            sorted_dets.extend(row)
        return JsonResponse({"boxes": sorted_dets, "count": len(sorted_dets)})
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@login_required
def auto_segment_yolo(request, acq_id):
    acq = _owned_acquisition(request, acq_id)
    if not acq:
        return JsonResponse({"error": "imagem não encontrada"}, status=404)
    project = acq.project
    if not project or not project.model_seg:
        return JsonResponse({"error": "Modelo de segmentação não configurado. Importe um modelo no painel de projetos."}, status=404)
    img = _load_ref_image(acq)
    if img is None:
        return JsonResponse({"error": "imagem não encontrada"}, status=404)
    try:
        from ultralytics import YOLO
    except ImportError:
        return JsonResponse({"error": "ultralytics não está instalado neste servidor (pip install ultralytics)."}, status=500)
    try:
        model = YOLO(project.model_seg.path)
        results = model(img, verbose=False)[0]
        img_h, img_w = img.shape[:2]
        if results.masks is None:
            return JsonResponse({"polygons": [], "count": 0})

        detections = []
        for mask_data in results.masks.data.cpu().numpy():
            mask_u8 = (mask_data * 255).astype(np.uint8)
            if mask_u8.shape != (img_h, img_w):
                mask_u8 = cv2.resize(mask_u8, (img_w, img_h))
            cnts, _ = cv2.findContours(mask_u8, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if not cnts:
                continue
            c = max(cnts, key=cv2.contourArea)
            x, y, w, h = cv2.boundingRect(c)
            detections.append((x, y, w, h, c))
        if not detections:
            return JsonResponse({"polygons": [], "count": 0})

        heights = sorted([d[3] for d in detections])
        median_h = heights[len(heights) // 2]
        tolerance_y = max(10, median_h // 2)
        detections.sort(key=lambda d: d[1])
        rows, current = [], []
        for d in detections:
            if not current or abs(d[1] - current[0][1]) <= tolerance_y:
                current.append(d)
            else:
                rows.append(current); current = [d]
        if current:
            rows.append(current)
        sorted_detections = []
        for row in rows:
            row.sort(key=lambda d: d[0])
            sorted_detections.extend(row)

        polygons = []
        for _, _, _, _, c in sorted_detections:
            epsilon = 0.008 * cv2.arcLength(c, True)
            approx = cv2.approxPolyDP(c, epsilon, True)
            closed = _closed_polygon(approx.reshape(-1, 2).tolist())
            if closed:
                polygons.append(closed)
        return JsonResponse({"polygons": polygons, "count": len(polygons)})
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@login_required
def auto_classify(request, acq_id):
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    acq = _owned_acquisition(request, acq_id)
    if not acq:
        return JsonResponse({"error": "imagem não encontrada"}, status=404)
    project = acq.project
    if not project or not project.model_cls:
        return JsonResponse({"error": "Modelo de classificação não configurado."}, status=404)
    if (project.model_cls_info or {}).get("algorithm") in ML_ALGORITHMS:
        # o CLS atual foi treinado pelo ambiente de classificacao por
        # assinatura espectral (Machine Learning -> "Treinar classificação"),
        # nao e um modelo YOLO de imagem -- essa previsao ainda nao foi
        # integrada aqui no Annotate (precisa da reflectancia do ROI, que so
        # existe DEPOIS de "Calcular ROIs", nao no momento de desenhar).
        return JsonResponse({"error": "O modelo CLS deste projeto foi treinado por assinatura "
                             "espectral (página Machine Learning) e ainda não é usado aqui no "
                             "Annotate -- essa previsão funciona sobre o ROI já medido, não a "
                             "imagem. Use Otsu/YOLO seg/det pra anotar automaticamente."}, status=400)
    img = _load_ref_image(acq)
    if img is None:
        return JsonResponse({"error": "imagem não encontrada"}, status=404)
    data = json.loads(request.body or "{}")
    boxes = data.get('boxes', [])
    ellipses = data.get('ellipses', [])
    polygons = data.get('polygons', [])
    try:
        from ultralytics import YOLO
    except ImportError:
        return JsonResponse({"error": "ultralytics não está instalado neste servidor (pip install ultralytics)."}, status=500)
    try:
        model = YOLO(project.model_cls.path)
        img_h, img_w = img.shape[:2]

        def classify_crop(crop):
            if crop.size == 0:
                return ""
            res = model(crop, verbose=False)[0]
            if hasattr(res, "probs") and res.probs is not None:
                return res.names[int(res.probs.top1)]
            return ""

        box_labels = []
        for (x1, y1, x2, y2) in boxes:
            crop = img[max(0, y1):min(img_h, y2), max(0, x1):min(img_w, x2)]
            box_labels.append(classify_crop(crop))

        def classify_points(pts_list):
            out = []
            for pts in pts_list:
                if not pts:
                    out.append(""); continue
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                x1, y1 = max(0, min(xs)), max(0, min(ys))
                x2, y2 = min(img_w, max(xs)), min(img_h, max(ys))
                out.append(classify_crop(img[y1:y2, x1:x2]))
            return out

        ellipse_labels = classify_points(ellipses)
        poly_labels = classify_points(polygons)

        return JsonResponse({"box_labels": box_labels, "ellipse_labels": ellipse_labels,
                             "poly_labels": poly_labels})
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


# ─────────────────────────────────────────────────────────────
# Machine Learning -- treino do classificador por assinatura espectral
# (scikit-learn, roda no proprio Pi: dataset tabular pequeno, sem precisar
# de GPU) e empacotamento de dataset YOLO pra segmentacao/deteccao (esses
# dois treinam FORA do Pi -- sem GPU nao rola -- aqui so preparamos o .zip
# no formato certo; o .pt treinado volta por upload em Machine Learning).
# ─────────────────────────────────────────────────────────────

ML_ALGORITHMS = {
    "random_forest": {
        "label": "Random Forest",
        "params": {
            "n_estimators":     {"type": "int", "min": 10, "max": 500, "step": 10, "default": 100},
            "max_depth":        {"type": "int_or_none", "min": 1, "max": 30, "step": 1, "default": None},
            "min_samples_leaf": {"type": "int", "min": 1, "max": 10, "step": 1, "default": 1},
        },
    },
    "svm": {
        "label": "SVM",
        "params": {
            "C":      {"type": "float", "min": 0.01, "max": 100.0, "step": 0.01, "default": 1.0, "log": True},
            "kernel": {"type": "choice", "choices": ["linear", "rbf", "poly"], "default": "rbf"},
            "gamma":  {"type": "choice", "choices": ["scale", "auto"], "default": "scale"},
        },
    },
    "logistic_regression": {
        "label": "Regressão Logística",
        "params": {
            "C":        {"type": "float", "min": 0.01, "max": 100.0, "step": 0.01, "default": 1.0, "log": True},
            "max_iter": {"type": "int", "min": 100, "max": 2000, "step": 100, "default": 500},
        },
    },
    "knn": {
        "label": "K-Nearest Neighbors",
        "params": {
            "n_neighbors": {"type": "int", "min": 1, "max": 20, "step": 1, "default": 5},
            "weights":     {"type": "choice", "choices": ["uniform", "distance"], "default": "uniform"},
        },
    },
}


def _clamp_params(algorithm, raw_params):
    """Sanitiza os hiperparametros recebidos do cliente contra os limites
    de ML_ALGORITHMS -- nunca confia em valor de fora da faixa (evita, por
    ex., travar o Pi com um n_estimators absurdo vindo do navegador)."""
    spec = ML_ALGORITHMS[algorithm]["params"]
    raw_params = raw_params or {}
    out = {}
    for name, p in spec.items():
        val = raw_params.get(name, p["default"])
        if p["type"] == "int":
            try:
                val = int(val)
            except (TypeError, ValueError):
                val = p["default"]
            val = max(p["min"], min(p["max"], val))
        elif p["type"] == "int_or_none":
            if val in (None, "", "none", "None"):
                val = None
            else:
                try:
                    val = max(p["min"], min(p["max"], int(val)))
                except (TypeError, ValueError):
                    val = p["default"]
        elif p["type"] == "float":
            try:
                val = float(val)
            except (TypeError, ValueError):
                val = p["default"]
            val = max(p["min"], min(p["max"], val))
        elif p["type"] == "choice":
            if val not in p["choices"]:
                val = p["default"]
        out[name] = val
    return out


def _build_estimator(algorithm, params):
    if algorithm == "random_forest":
        from sklearn.ensemble import RandomForestClassifier
        return RandomForestClassifier(
            n_estimators=params["n_estimators"], max_depth=params["max_depth"],
            min_samples_leaf=params["min_samples_leaf"], random_state=42, n_jobs=1)
    if algorithm == "svm":
        from sklearn.svm import SVC
        return SVC(C=params["C"], kernel=params["kernel"], gamma=params["gamma"], random_state=42)
    if algorithm == "logistic_regression":
        from sklearn.linear_model import LogisticRegression
        return LogisticRegression(C=params["C"], max_iter=params["max_iter"])
    if algorithm == "knn":
        from sklearn.neighbors import KNeighborsClassifier
        return KNeighborsClassifier(n_neighbors=params["n_neighbors"], weights=params["weights"])
    raise ValueError(f"algoritmo desconhecido: {algorithm}")


def _roi_classifier_dataset(project):
    """Monta X (reflectancia -- 1 feature por banda de LED_BANDS) / y
    (condicao da bandeja, ver _condition_of) a partir dos ROIMeasurement do
    projeto. So entram ROIs com reflectancia calculada em TODAS as bandas
    (precisa de calibracao 100%/0% -- sem isso o ROI so tem bruto, ver
    roi_measurement_compute) E com condicao definida (ignora
    NO_CONDITION_LABEL -- isso e "ainda nao rotulado", nao uma classe de
    verdade). Retorna (X, y, band_list, class_counts)."""
    band_list = list(LED_BANDS.keys())
    rois = (ROIMeasurement.objects.filter(project=project)
            .select_related('acquisition', 'acquisition__annotation'))
    usable = []
    for r in rois:
        refl = r.reflectance or {}
        if not all(refl.get(b) is not None for b in band_list):
            continue
        condition = _condition_of(r.acquisition)
        if condition == NO_CONDITION_LABEL:
            continue
        usable.append((r, condition))
    # Fluorescencia entra como feature extra ("F:<canal>", valor liquido)
    # so nos canais que TODOS os ROIs usaveis tem -- um ROI sem o canal
    # (ex.: aquisicao feita antes de a etapa existir) nao pode virar buraco no X.
    fluor_keys = None
    for r, _c in usable:
        ks = {k for k, v in (r.fluorescence or {}).items() if v.get("net") is not None}
        fluor_keys = ks if fluor_keys is None else (fluor_keys & ks)
    fluor_keys = sorted(fluor_keys or [])
    X, y = [], []
    for r, condition in usable:
        X.append([r.reflectance[b] for b in band_list] + [r.fluorescence[k]["net"] for k in fluor_keys])
        y.append(condition)
    band_list = band_list + [f"F:{k}" for k in fluor_keys]
    class_counts = {}
    for c in y:
        class_counts[c] = class_counts.get(c, 0) + 1
    return np.array(X, dtype=float), np.array(y), band_list, class_counts


def _dataset_readiness(class_counts):
    """(pronto, motivo) -- precisa de pelo menos 2 condicoes diferentes e
    pelo menos 2 ROIs na condicao com menos amostras (minimo pra um k-fold
    com k=2 fazer sentido)."""
    n_classes = len(class_counts)
    if n_classes < 2:
        return False, "Precisa de pelo menos 2 condições diferentes com ROIs medidos (ex.: 'verde' e 'normal')."
    min_class = min(class_counts.values()) if class_counts else 0
    if min_class < 2:
        return False, f"A condição com menos ROIs medidos só tem {min_class} — precisa de pelo menos 2 por condição."
    return True, ""


@login_required
@require_project
def ml_classifier_estimate(request):
    """Estimativa de tempo de treino ANTES do usuario confirmar -- cronometra
    UM fit de verdade (algoritmo + hiperparametros escolhidos, dataset
    COMPLETO) e multiplica pela quantidade de fits que o treino real vai
    fazer (k-fold + 1 final). Testamos primeiro extrapolar a partir de uma
    amostra pequena (mais rapido), mas pra Random Forest o custo e dominado
    pelo numero de arvores (overhead de paralelismo do joblib por arvore),
    quase nao pelo tamanho da amostra -- extrapolar por proporcao de amostra
    superestimava em ~8x. Medir o fit inteiro de uma vez e mais lento (da
    ordem de 1 fit real) mas correto pra qualquer algoritmo."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    data = json.loads(request.body or "{}")
    algorithm = data.get('algorithm')
    if algorithm not in ML_ALGORITHMS:
        return JsonResponse({"ok": False, "error": "Algoritmo desconhecido."}, status=400)
    params = _clamp_params(algorithm, data.get('params'))
    X, y, _band_list, class_counts = _roi_classifier_dataset(project)
    ready, reason = _dataset_readiness(class_counts)
    if not ready:
        return JsonResponse({"ok": False, "error": reason}, status=400)
    try:
        from sklearn.preprocessing import StandardScaler
        est = _build_estimator(algorithm, params)
        t0 = time.perf_counter()
        est.fit(StandardScaler().fit_transform(X), y)
        per_fit = max(time.perf_counter() - t0, 0.001)
        k = min(5, min(class_counts.values()))
        estimate = per_fit * (k + 1)  # k fits da validacao cruzada + 1 fit final com tudo
        return JsonResponse({"ok": True, "estimated_seconds": round(estimate, 3), "n_samples": len(X), "cv_folds": k})
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


@login_required
@require_project
def ml_classifier_train(request):
    """Treina de verdade: valida com k-fold estratificado (k = min(5, menor
    classe)) pra medir acuracia sem enviesar com os mesmos dados usados no
    treino, depois treina um modelo final com TODOS os dados e salva (joblib)
    em project.model_cls -- e o que auto_classify vai carregar depois pra
    prever a condicao de um ROI novo pela assinatura espectral dele."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    data = json.loads(request.body or "{}")
    algorithm = data.get('algorithm')
    if algorithm not in ML_ALGORITHMS:
        return JsonResponse({"ok": False, "error": "Algoritmo desconhecido."}, status=400)
    params = _clamp_params(algorithm, data.get('params'))
    X, y, band_list, class_counts = _roi_classifier_dataset(project)
    ready, reason = _dataset_readiness(class_counts)
    if not ready:
        return JsonResponse({"ok": False, "error": reason}, status=400)
    try:
        from sklearn.preprocessing import StandardScaler
        from sklearn.model_selection import StratifiedKFold
        from sklearn.metrics import confusion_matrix
        from sklearn.pipeline import Pipeline
        import joblib

        classes = sorted(class_counts.keys())
        k = min(5, min(class_counts.values()))
        skf = StratifiedKFold(n_splits=k, shuffle=True, random_state=42)

        t0 = time.perf_counter()
        accuracies = []
        y_pred_cv = np.empty_like(y)
        for train_idx, test_idx in skf.split(X, y):
            fold_pipe = Pipeline([("scaler", StandardScaler()), ("clf", _build_estimator(algorithm, params))])
            fold_pipe.fit(X[train_idx], y[train_idx])
            pred = fold_pipe.predict(X[test_idx])
            y_pred_cv[test_idx] = pred
            accuracies.append(float((pred == y[test_idx]).mean()))
        cm = confusion_matrix(y, y_pred_cv, labels=classes)

        final_pipe = Pipeline([("scaler", StandardScaler()), ("clf", _build_estimator(algorithm, params))])
        final_pipe.fit(X, y)
        train_seconds = time.perf_counter() - t0

        feature_importance = None
        clf = final_pipe.named_steps["clf"]
        if hasattr(clf, "feature_importances_"):
            feature_importance = [{"band": b, "importance": float(v)}
                                   for b, v in zip(band_list, clf.feature_importances_)]
        elif hasattr(clf, "coef_"):
            coefs = np.abs(clf.coef_).mean(axis=0)  # multi-classe: 1 linha de coef por classe, tira a media
            feature_importance = [{"band": b, "importance": float(v)} for b, v in zip(band_list, coefs)]

        if project.model_cls:
            project.model_cls.delete(save=False)  # nao deixa modelo antigo orfao em disco
        buf = io.BytesIO()
        joblib.dump(final_pipe, buf)
        buf.seek(0)
        project.model_cls.save(f"cls_{algorithm}.joblib", ContentFile(buf.read()), save=False)

        info = {
            "algorithm": algorithm, "params": params, "bands": band_list,
            "classes": classes, "cv_folds": k,
            "cv_accuracy_mean": float(np.mean(accuracies)), "cv_accuracy_std": float(np.std(accuracies)),
            "confusion_matrix": cm.tolist(), "n_samples": len(X),
            "feature_importance": feature_importance,
            "trained_at": timezone.now().isoformat(), "train_seconds": round(train_seconds, 3),
        }
        project.model_cls_info = info
        project.save(update_fields=["model_cls", "model_cls_info"])
        return JsonResponse({"ok": True, "info": info})
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


YOLO_KIT_DIR = Path(__file__).resolve().parent / "yolo_kit"
YOLO_KIT_FILES = ["LEIA-ME.txt", "requirements.txt", "yolo_trainer_gui.py", "iniciar_treino.bat", "iniciar_treino.sh",
                  "logo.png", "icon.png"]


@login_required
def ml_training_kit_download(request):
    """Ferramenta de treino (GUI + atalhos + LEIA-ME), baixada uma vez so --
    independe do dataset. Quem treina extrai isso uma vez e aponta o
    data.yaml de cada dataset exportado pela GUI."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in YOLO_KIT_FILES:
            info = zipfile.ZipInfo(f"spectralcrops_treino/{name}")
            info.external_attr = (0o755 if name.endswith(".sh") else 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            with open(YOLO_KIT_DIR / name, "rb") as fh:
                zf.writestr(info, fh.read())
    buf.seek(0)
    return FileResponse(buf, as_attachment=True, filename="spectralcrops_treino.zip")


@login_required
@require_project
def ml_dataset_export(request):
    """Empacota um dataset YOLO (segmentacao ou deteccao) com anotacoes do
    projeto ativo -- imagens + labels em images/<train|val>/ e
    labels/<train|val>/ + data.yaml, pronto pra treinar fora do Pi (sem GPU
    aqui, o treino de verdade acontece em outra maquina/Colab, ver
    spectral_app/yolo_kit/yolo_trainer_gui.py) e depois subir o .pt resultante em Machine
    Learning. Chamado tanto pelo botao 'Exportar' de Annotations (`ids` = so
    as amostras selecionadas ali) quanto pela pagina Machine Learning
    (sem `ids` = todas as amostras anotadas do projeto)."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST"}, status=405)
    project = _get_active_project(request)
    data = json.loads(request.body or "{}")
    task = data.get('task')
    if task not in ('seg', 'det'):
        return JsonResponse({"ok": False, "error": "task deve ser 'seg' ou 'det'"}, status=400)
    try:
        val_split = float(data.get('val_split', 0.2))
    except (TypeError, ValueError):
        val_split = 0.2
    val_split = max(0.05, min(0.5, val_split))
    ids = data.get('ids') or None

    anns_qs = Annotation.objects.filter(acquisition__project=project).select_related('acquisition')
    if ids:
        anns_qs = anns_qs.filter(acquisition_id__in=ids)
    items = []
    all_labels = set()
    for a in anns_qs:
        # "seg" combina elipse + poligono -- os dois sao contorno fechado
        # valido pra treinar segmentacao, so moram em campos separados
        # desde que pararam de ser confundidos um com o outro (ver models.py).
        if task == 'seg':
            shapes = list(a.ellipses) + list(a.polygons)
            labels = list(a.ellipse_labels or [""] * len(a.ellipses)) + list(a.poly_labels or [""] * len(a.polygons))
            shapes, labels, _ = _keep_closed(shapes, labels)
        else:
            shapes, labels = a.boxes, a.labels
        if not shapes:
            continue
        dims = _acq_image_dims(a.acquisition)
        img_path = _acquisition_ref_image_path(a.acquisition)
        if not dims or not img_path:
            continue
        img_w, img_h = dims
        labels = labels or [""] * len(shapes)
        if task == 'det':
            all_labels.update(l for l in labels if l)
        items.append((a.acquisition, img_path, shapes, labels, img_w, img_h))

    if not items:
        shape_kind = "polígonos" if task == 'seg' else "caixas"
        return JsonResponse({"ok": False,
            "error": f"Nenhuma anotação com {shape_kind} encontrada nesse projeto."}, status=400)

    if task == 'seg':
        # Segmentacao e binaria: so separa amostra de fundo, o label de cada
        # forma (condicao/tipo) nao entra no treino.
        label_map = {"amostra": 0}
    else:
        label_map = {lbl: i for i, lbl in enumerate(sorted(all_labels))} if all_labels else {"": 0}

    rng = np.random.RandomState(42)
    order = list(range(len(items)))
    rng.shuffle(order)
    n_val = max(1, round(len(order) * val_split)) if len(order) > 1 else 0
    val_idx = set(order[:n_val])

    names_yaml = "\n".join(f"  {i}: {name or 'sem_label'}"
                            for name, i in sorted(label_map.items(), key=lambda kv: kv[1]))
    data_yaml = f"path: .\ntrain: images/train\nval: images/val\nnames:\n{names_yaml}\n"

    def work(report):
        def write(fh):
            with zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED) as zf:
                for i, (acq, img_path, shapes, labels, img_w, img_h) in enumerate(items):
                    split = "val" if i in val_idx else "train"
                    stem = re.sub(r'[^A-Za-z0-9_.-]+', '_', acq.name or f"acq_{acq.id}")
                    ext = os.path.splitext(img_path)[1] or ".png"

                    lines = []
                    for shape, lbl in zip(shapes, labels):
                        cls = 0 if task == 'seg' else label_map.get(lbl, 0)
                        if task == 'seg':
                            pts_norm = " ".join(f"{x / img_w:.6f} {y / img_h:.6f}" for x, y in shape)
                            lines.append(f"{cls} {pts_norm}")
                        else:
                            x1, y1, x2, y2 = shape
                            cx, cy = ((x1 + x2) / 2) / img_w, ((y1 + y2) / 2) / img_h
                            bw, bh = (x2 - x1) / img_w, (y2 - y1) / img_h
                            lines.append(f"{cls} {cx:.6f} {cy:.6f} {bw:.6f} {bh:.6f}")

                    zf.write(img_path, f"images/{split}/{stem}{ext}")
                    zf.writestr(f"labels/{split}/{stem}.txt", "\n".join(lines))
                    report(0.95 * (i + 1) / len(items))
                zf.writestr("data.yaml", data_yaml)
        return _write_temp_file(".zip", write)

    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    job_id = _export_job_start(request.user, f"dataset_{task}_{stamp}.zip", work)
    return JsonResponse({"job": job_id})
