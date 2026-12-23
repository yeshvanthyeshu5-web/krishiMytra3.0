from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import numpy as np
import pennylane as qml
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sklearn.preprocessing import MinMaxScaler
from sklearn.svm import SVC

FEATURES = ["N", "P", "K", "temperature", "humidity", "ph", "rainfall"]
DATABASE_PATH = Path(os.getenv("TERRA_DATABASE_PATH", Path(__file__).with_name("terraqml.sqlite3")))
DATASET_PATH = Path(__file__).resolve().parent.parent / "data" / "Crop_recommendation.csv"
DATASET_SOURCE = "Crop Recommendation Dataset by Atharva Ingle on Kaggle (Apache 2.0)"
TOKEN_SECRET = os.getenv("TERRA_TOKEN_SECRET", "local-development-secret-change-before-deploy").encode()
TOKEN_LIFETIME_SECONDS = 60 * 60 * 24 * 7

app = FastAPI(title="KrishiMytra Farmer API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
bearer = HTTPBearer(auto_error=False)


class SignupRequest(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=8, max_length=128)


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class SoilReading(BaseModel):
    N: float = Field(ge=0, le=200)
    P: float = Field(ge=0, le=200)
    K: float = Field(ge=0, le=250)
    temperature: float = Field(ge=-10, le=60)
    humidity: float = Field(ge=0, le=100)
    ph: float = Field(ge=0, le=14)
    rainfall: float = Field(ge=0, le=1000)


class FarmerReading(SoilReading):
    country: str = Field(default="", max_length=80)
    region: str = Field(default="", max_length=100)
    place: str = Field(default="", max_length=100)
    plot_area: Optional[float] = Field(default=None, gt=0, le=1_000_000)
    plot_unit: str = Field(default="acre", pattern="^(acre|hectare)$")


class CropQuestion(BaseModel):
    message: str = Field(min_length=1, max_length=1200)
    language: str = Field(default="en", pattern="^(en|hi|kn)$")
    crop: str = Field(default="", max_length=80)
    top_crops: list[str] = Field(default_factory=list, max_length=3)
    country: str = Field(default="", max_length=80)
    region: str = Field(default="", max_length=100)
    place: str = Field(default="", max_length=100)
    plot_area: Optional[float] = Field(default=None, gt=0, le=1_000_000)
    plot_unit: str = Field(default="acre", pattern="^(acre|hectare)$")
    expected_yield_per_area: Optional[float] = Field(default=None, ge=0, le=100_000)
    selling_price_per_kg: Optional[float] = Field(default=None, ge=0, le=1_000_000)
    production_cost_per_area: Optional[float] = Field(default=None, ge=0, le=1_000_000_000)
    currency: str = Field(default="", max_length=12)


def connect_database() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_database() -> None:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect_database() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )"""
        )


initialize_database()


class QuantumCropKernelModel:
    def __init__(self) -> None:
        self.scaler = MinMaxScaler(feature_range=(0.0, float(np.pi)))
        self.device = qml.device("default.qubit", wires=len(FEATURES))

        @qml.qnode(self.device)
        def quantum_state(features):
            for wire, angle in enumerate(features):
                qml.RY(angle, wires=wire)
            for wire in range(len(FEATURES) - 1):
                qml.CNOT(wires=[wire, wire + 1])
            qml.CNOT(wires=[len(FEATURES) - 1, 0])
            return qml.state()

        self.quantum_state = quantum_state

    def _states(self, features: np.ndarray) -> np.ndarray:
        scaled = self.scaler.transform(features)
        return np.asarray([self.quantum_state(row) for row in scaled], dtype=np.complex128)

    def fit(self, features: pd.DataFrame, labels: pd.Series) -> None:
        values = features[FEATURES].to_numpy(dtype=float)
        self.scaler.fit(values)
        states = self._states(values)
        kernel = np.abs(states @ states.conj().T) ** 2
        self.training_states = states
        self.labels = labels.astype(str).to_numpy()
        self.classes = np.asarray(sorted(set(self.labels)))
        self.svc = SVC(kernel="precomputed", probability=True, decision_function_shape="ovo")
        self.svc.fit(kernel, self.labels)

    def predict_proba(self, features: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        values = features[FEATURES].to_numpy(dtype=float)
        states = self._states(values)
        kernel = np.abs(states @ self.training_states.conj().T) ** 2
        return self.svc.classes_, self.svc.predict_proba(kernel)


def load_crop_recommender() -> tuple[QuantumCropKernelModel, dict[str, Any]]:
    if not DATASET_PATH.is_file():
        raise RuntimeError(f"Bundled crop dataset not found: {DATASET_PATH}")
    frame = pd.read_csv(DATASET_PATH)
    required_columns = {*FEATURES, "label"}
    if not required_columns.issubset(frame.columns):
        raise RuntimeError("Bundled crop dataset is missing required feature or label columns.")
    frame = frame.dropna(subset=[*FEATURES, "label"])
    model = QuantumCropKernelModel()
    model.fit(frame[FEATURES], frame["label"].astype(str))
    dataset_info = {
        "filename": DATASET_PATH.name,
        "rows": len(frame),
        "crop_count": int(frame["label"].nunique()),
        "crops": sorted(frame["label"].astype(str).unique().tolist()),
        "source": DATASET_SOURCE,
    }
    return model, dataset_info


crop_model, project_dataset_info = load_crop_recommender()


def normalize_email(email: str) -> str:
    normalized = email.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", normalized):
        raise HTTPException(status_code=422, detail="Enter a valid email address.")
    return normalized


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"{salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt_hex, digest_hex = stored_hash.split("$", maxsplit=1)
        expected = bytes.fromhex(digest_hex)
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 310_000)
    return hmac.compare_digest(actual, expected)


DEMO_EMAIL = "demo@krishimytra.local"
DEMO_PASSWORD = "demo1234"


def ensure_demo_account() -> None:
    with connect_database() as connection:
        row = connection.execute("SELECT id FROM users WHERE email = ?", (DEMO_EMAIL,)).fetchone()
        if row is None:
            connection.execute(
                "INSERT INTO users (name, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
                ("Demo Farmer", DEMO_EMAIL, hash_password(DEMO_PASSWORD), int(time.time())),
            )


ensure_demo_account()


def create_token(user_id: int) -> str:
    payload = f"{user_id}:{int(time.time()) + TOKEN_LIFETIME_SECONDS}".encode()
    encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    signature = hmac.new(TOKEN_SECRET, encoded.encode(), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer),
) -> dict[str, Any]:
    unauthorized = HTTPException(status_code=401, detail="Sign in to continue.")
    if credentials is None:
        raise unauthorized
    try:
        encoded, signature = credentials.credentials.split(".", maxsplit=1)
        expected = hmac.new(TOKEN_SECRET, encoded.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise unauthorized
        payload = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
        user_id_text, expires_text = payload.split(":", maxsplit=1)
        if int(expires_text) < int(time.time()):
            raise unauthorized
        user_id = int(user_id_text)
    except (ValueError, UnicodeDecodeError):
        raise unauthorized from None
    with connect_database() as connection:
        user = connection.execute(
            "SELECT id, name, email FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    if user is None:
        raise unauthorized
    return dict(user)


def issue_auth_response(user: dict[str, Any]) -> dict[str, Any]:
    return {
        "access_token": create_token(int(user["id"])),
        "token_type": "bearer",
        "user": {"name": user["name"], "email": user["email"]},
    }


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "KrishiMytra Farmer API"}


@app.post("/api/auth/signup")
def signup(request: SignupRequest) -> dict[str, Any]:
    email = normalize_email(request.email)
    name = request.name.strip()
    if len(name) < 2:
        raise HTTPException(status_code=422, detail="Enter your name.")
    with connect_database() as connection:
        try:
            cursor = connection.execute(
                "INSERT INTO users (name, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
                (name, email, hash_password(request.password), int(time.time())),
            )
        except sqlite3.IntegrityError as error:
            raise HTTPException(status_code=409, detail="An account with this email already exists.") from error
        user = {"id": cursor.lastrowid, "name": name, "email": email}
    return issue_auth_response(user)


@app.post("/api/auth/login")
def login(request: LoginRequest) -> dict[str, Any]:
    email = normalize_email(request.email)
    with connect_database() as connection:
        row = connection.execute(
            "SELECT id, name, email, password_hash FROM users WHERE email = ?", (email,)
        ).fetchone()
    if row is None or not verify_password(request.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    return issue_auth_response(dict(row))


@app.post("/api/auth/demo")
def demo_login() -> dict[str, Any]:
    ensure_demo_account()
    with connect_database() as connection:
        row = connection.execute(
            "SELECT id, name, email, password_hash FROM users WHERE email = ?", (DEMO_EMAIL,)
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=500, detail="Demo account could not be prepared.")
    return issue_auth_response(dict(row))


@app.get("/api/auth/me")
def current_account(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    return {"name": user["name"], "email": user["email"]}


@app.get("/api/profile")
def profile(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    return {"trained": True, "dataset": project_dataset_info}


@app.post("/api/recommend")
def recommend(
    reading: FarmerReading, user: dict[str, Any] = Depends(get_current_user)
) -> dict[str, Any]:
    row = pd.DataFrame([reading.model_dump()], columns=FEATURES)
    classes, probability_rows = crop_model.predict_proba(row)
    probabilities = probability_rows[0]
    ranked_indices = probabilities.argsort()[::-1][:3]
    recommendations = [
        {"crop": str(classes[index]), "score": float(probabilities[index])}
        for index in ranked_indices
    ]
    return {
        "recommendations": recommendations,
        "note": "These are model rankings based on the bundled reference dataset, not a guarantee of yield.",
        "farm": {
            "country": reading.country,
            "region": reading.region,
            "place": reading.place,
            "plot_area": reading.plot_area,
            "plot_unit": reading.plot_unit,
        },
    }


@app.post("/api/chat")
def crop_chat(
    question: CropQuestion, user: dict[str, Any] = Depends(get_current_user)
) -> dict[str, str]:
    message = question.message.casefold()
    lang = question.language
    requested_crop = question.crop.strip().casefold()
    available_crops = {str(crop).casefold(): str(crop) for crop in crop_model.classes}
    crop = available_crops.get(requested_crop)
    if crop is None and question.top_crops:
        crop = available_crops.get(question.top_crops[0].casefold())
    if crop is None:
        crop = next(
            (
                candidate
                for normalized, candidate in available_crops.items()
                if re.search(rf"(?<!\w){re.escape(normalized)}(?!\w)", message)
            ),
            None,
        )

    roi_terms = ("roi", "profit", "revenue", "cost", "return", "लाभ", "कमाई", "खर्च", "ಆದಾಯ", "ಲಾಭ", "ವೆಚ್ಚ", "வருமானம்", "செலவு")
    fertilizer_terms = ("fertil", "manure", "npk", "nitrogen", "phosph", "potash", "उर्वरक", "खाद", "नाइट्रोजन", "ರಸಗೊಬ್ಬರ", "ಗೊಬ್ಬರ", "ಸಾರಜನಕ", "ರಂಜಕ", "ಪೊಟ್ಯಾಸಿಯಂ", "உரம்", "சத்து", "நைட்ரஜன்")
    location_terms = ("season", "weather", "region", "location", "when to plant", "ಮಳೆ", "ಹವಾಮಾನ", "ಋತು", "ಬಿತ್ತನೆ", "ಮೌಸಮ್", "इलाके", "कब बोएं", "வானிலை", "பருவம்", "எப்போது நடவு")

    if any(term in message for term in roi_terms):
        missing = []
        if not crop:
            missing.append("a crop from the recommendations")
        if question.plot_area is None:
            missing.append("plot size")
        if question.expected_yield_per_area is None:
            missing.append(f"expected yield per {question.plot_unit}")
        if question.selling_price_per_kg is None:
            missing.append("selling price per kg")
        if question.production_cost_per_area is None:
            missing.append(f"production cost per {question.plot_unit}")
        if missing:
            if lang == "hi":
                answer = "ROI का अनुमान लगाने के लिए यह जानकारी भरें: " + ", ".join(missing) + ". ये आपकी धारणाएं होंगी, उपज की गारंटी नहीं।"
            elif lang == "kn":
                answer = "ROI ಅಂದಾಜಿಸಲು ಈ ವಿವರಗಳನ್ನು ನಮೂದಿಸಿ: " + ", ".join(missing) + ". ಇವು ನಿಮ್ಮ ಅಂದಾಜುಗಳು ಮಾತ್ರ; ಇಳುವರಿಯ ಖಾತರಿ ಅಲ್ಲ."
            else:
                answer = "To estimate ROI, provide: " + ", ".join(missing) + ". These are your assumptions, not a yield guarantee."
        else:
            assert crop is not None
            assert question.plot_area is not None
            assert question.expected_yield_per_area is not None
            assert question.selling_price_per_kg is not None
            assert question.production_cost_per_area is not None
            gross = question.plot_area * question.expected_yield_per_area * question.selling_price_per_kg
            cost = question.plot_area * question.production_cost_per_area
            net = gross - cost
            roi_percent = net / cost * 100 if cost > 0 else None
            currency = f" {question.currency.strip()}" if question.currency.strip() else ""
            roi_text = "ROI is not defined when entered production cost is zero." if roi_percent is None else f"Estimated ROI: {roi_percent:.1f}% of entered production cost."
            if lang == "hi":
                roi_text = "दर्ज लागत शून्य होने पर ROI परिभाषित नहीं है।" if roi_percent is None else f"अनुमानित ROI: दर्ज उत्पादन लागत का {roi_percent:.1f}%。"
                answer = (
                    f"{question.plot_area:g} {question.plot_unit} पर {crop} का उदाहरण: कुल बिक्री {gross:,.2f}{currency}, "
                    f"उत्पादन लागत {cost:,.2f}{currency}, अन्य शुल्कों से पहले शुद्ध राशि {net:,.2f}{currency}। {roi_text} "
                    "यह केवल आपकी उपज, कीमत और लागत की धारणाओं पर आधारित है; कर, वित्त, कीमत में बदलाव और नुकसान शामिल नहीं हैं।"
                )
            elif lang == "kn":
                roi_text = "ನಮೂದಿಸಿದ ಉತ್ಪಾದನಾ ವೆಚ್ಚ ಶೂನ್ಯವಾಗಿದ್ದರೆ ROI ಲೆಕ್ಕಿಸಲಾಗುವುದಿಲ್ಲ." if roi_percent is None else f"ಅಂದಾಜು ROI: ನಮೂದಿಸಿದ ಉತ್ಪಾದನಾ ವೆಚ್ಚದ ಮೇಲೆ {roi_percent:.1f}%."
                answer = (
                    f"{question.plot_area:g} {question.plot_unit} ಜಮೀನಿನಲ್ಲಿ {crop}ಗೆ ಉದಾಹರಣೆ: ಒಟ್ಟು ಆದಾಯ {gross:,.2f}{currency}, "
                    f"ಉತ್ಪಾದನಾ ವೆಚ್ಚ {cost:,.2f}{currency}, ಇತರೆ ಶುಲ್ಕಗಳ ಮೊದಲು ನಿವ್ವಳ ಮೊತ್ತ {net:,.2f}{currency}. {roi_text} "
                    "ಇದು ನಿಮ್ಮ ಇಳುವರಿ, ಬೆಲೆ ಮತ್ತು ವೆಚ್ಚದ ಅಂದಾಜುಗಳನ್ನು ಮಾತ್ರ ಬಳಸುತ್ತದೆ; ತೆರಿಗೆ, ಹಣಕಾಸು ವೆಚ್ಚ, ಬೆಲೆ ಬದಲಾವಣೆ ಅಥವಾ ನಷ್ಟಗಳನ್ನು ಒಳಗೊಂಡಿಲ್ಲ."
                )
            else:
                answer = (
                    f"Illustrative estimate for {crop} on {question.plot_area:g} {question.plot_unit}: "
                    f"gross revenue {gross:,.2f}{currency}, production cost {cost:,.2f}{currency}, "
                    f"net before other charges {net:,.2f}{currency}. {roi_text} "
                    "This uses only your yield, price, and cost assumptions; it excludes taxes, financing, price changes, and losses."
                )
    elif any(term in message for term in fertilizer_terms):
        if not crop:
            if lang == "hi":
                answer = "किस फसल के लिए NPK संदर्भ चाहिए? पहले सुझावों में से फसल चुनें। यह डेटा उर्वरक की मात्रा या उत्पाद नहीं बताता।"
            elif lang == "kn":
                answer = "ಯಾವ ಬೆಳೆಗೆ NPK ಉಲ್ಲೇಖ ಬೇಕು? ಸಲಹೆಗಳಲ್ಲಿ ಒಂದು ಬೆಳೆಯನ್ನು ಆಯ್ಕೆಮಾಡಿ. ಈ ಡೇಟಾ ರಸಗೊಬ್ಬರದ ಉತ್ಪನ್ನ ಅಥವಾ ಬಳಕೆಯ ಪ್ರಮಾಣವನ್ನು ಸೂಚಿಸುವುದಿಲ್ಲ."
            else:
                answer = "Which crop should I look up? Choose one of your suggested crops. This dataset does not specify fertilizer products or application doses."
        else:
            crop_rows = pd.read_csv(DATASET_PATH)
            crop_rows = crop_rows[crop_rows["label"].astype(str).str.casefold() == crop.casefold()]
            ranges = {
                nutrient: (
                    float(crop_rows[nutrient].quantile(0.25)),
                    float(crop_rows[nutrient].median()),
                    float(crop_rows[nutrient].quantile(0.75)),
                )
                for nutrient in ("N", "P", "K")
            }
            range_text = "; ".join(
                f"{name} observed middle 50% {low:.0f}-{high:.0f} (median {median:.0f})"
                for name, (low, median, high) in ranges.items()
            )
            if lang == "hi":
                answer = (
                    f"{crop} के लिए शामिल डेटा का मिट्टी N/P/K संदर्भ: {range_text}। "
                    "ये डेटा फीचर मान हैं, उर्वरक की मात्रा या खेत के लिए निर्देश नहीं। उत्पाद और मात्रा चुनने के लिए मिट्टी जांच तथा स्थानीय कृषि विशेषज्ञ की सलाह लें।"
                )
            elif lang == "kn":
                answer = (
                    f"{crop} ಬೆಳೆಗಾಗಿ ಸೇರಿಸಿದ ಡೇಟಾದ ಮಣ್ಣಿನ N/P/K ಉಲ್ಲೇಖ: {range_text}. "
                    "ಇವು ಡೇಟಾದ ಮಣ್ಣಿನ ಅಂಶ ಮೌಲ್ಯಗಳು ಮಾತ್ರ; ರಸಗೊಬ್ಬರದ ಪ್ರಮಾಣ ಅಥವಾ ಹೊಲಕ್ಕೆ ನೀಡುವ ಸೂಚನೆಗಳಲ್ಲ. ಉತ್ಪನ್ನ ಮತ್ತು ಪ್ರಮಾಣ ನಿರ್ಧರಿಸಲು ಮಣ್ಣು ಪರೀಕ್ಷೆ ಮಾಡಿ ಸ್ಥಳೀಯ ಕೃಷಿ ತಜ್ಞರನ್ನು ಸಂಪರ್ಕಿಸಿ."
                )
            else:
                answer = (
                    f"For {crop}, the bundled dataset's soil N/P/K reference is: {range_text}. "
                    "These are dataset feature values, not fertilizer application rates or a field prescription. "
                    "Use a local soil test and agricultural professional to choose products and doses."
                )
    elif any(term in message for term in location_terms):
        if lang == "hi":
            answer = "देश और स्थान आपकी खेत जानकारी में दर्ज हैं, लेकिन संदर्भ डेटासेट स्थान या मौसम के अनुसार नहीं है। यह सलाह स्थानीय मौसम, मौसम/सीजन या बोआई तारीख के लिए कैलिब्रेटेड नहीं है। स्थानीय कृषि विशेषज्ञ से पुष्टि करें।"
        elif lang == "kn":
            answer = "ದೇಶ ಮತ್ತು ಸ್ಥಳವನ್ನು ನಿಮ್ಮ ಹೊಲದ ವಿವರದಲ್ಲಿ ದಾಖಲಿಸಲಾಗಿದೆ. ಆದರೆ ಉಲ್ಲೇಖ ಡೇಟಾ ಸ್ಥಳ ಅಥವಾ ಹವಾಮಾನ ಆಧಾರಿತವಲ್ಲ. ಸ್ಥಳೀಯ ಹವಾಮಾನ, ಋತು ಅಥವಾ ಬಿತ್ತನೆ ದಿನಾಂಕಕ್ಕೆ ಇದು ಹೊಂದಿಸಲ್ಪಟ್ಟಿಲ್ಲ; ಸ್ಥಳೀಯ ಕೃಷಿ ತಜ್ಞರೊಂದಿಗೆ ಪರಿಶೀಲಿಸಿ."
        else:
            location = ", ".join(part for part in (question.place, question.region, question.country) if part)
            answer = f"{location + ': ' if location else ''}Your location is recorded, but the bundled dataset is not location- or season-specific. Suggestions are not calibrated for local weather or planting dates; confirm with local agricultural guidance."
    elif any(term in message for term in ("crop", "suitable", "recommend", "grow", "ಫಸಲು", "ಬೆಳೆ", "ಸೂಕ್ತ", "ಶಿಫಾರಸು", "फसल", "பயிர்")):
        crops = question.top_crops or ([crop] if crop else [])
        if crops:
            crop_rows = pd.read_csv(DATASET_PATH)
            summaries = []
            for recommended_crop in crops[:3]:
                rows = crop_rows[crop_rows["label"].astype(str).str.casefold() == str(recommended_crop).casefold()]
                if not rows.empty:
                    medians = {feature: float(rows[feature].median()) for feature in FEATURES}
                    summaries.append(
                        f"{recommended_crop}: dataset medians N={medians['N']:.0f}, P={medians['P']:.0f}, "
                        f"K={medians['K']:.0f}, temperature={medians['temperature']:.1f} C, "
                        f"humidity={medians['humidity']:.1f}%, pH={medians['ph']:.1f}, rainfall={medians['rainfall']:.1f} mm"
                    )
            answer = (
                "Top current model matches: " + ", ".join(crops[:3]) + ". "
                + ("Dataset reference profiles — " + "; ".join(summaries) + ". " if summaries else "")
                + "These are rankings from the bundled reference dataset, not guaranteed yield or a planting recommendation."
            )
        else:
            answer = "Enter all seven field measurements and request crop suggestions first. I can then explain the returned crop matches."
    else:
        crop_name = crop or (question.top_crops[0] if question.top_crops else "")
        greeting = any(term in message for term in ("hello", "hi ", "hey", "namaste", "namaskar", "नमस्ते", "नमस्कार"))
        irrigation_terms = ("irrigat", "water", "drip", "watering", "सिंचाई", "पानी", "నీరు", "ನೀರ")
        pest_terms = ("pest", "disease", "insect", "fungus", "leaf spot", "blight", "कीट", "रोग", "ಕೀಟ", "ರೋಗ")
        soil_terms = ("soil", "npk", "ph", "fertil", "nutrient", "मिट्टी", "मृदा", "ಮಣ್ಣು")
        market_terms = ("market", "price", "sell", "mandi", "बाजार", "भाव", "ಮಾರುಕಟ್ಟೆ", "ಬೆಲೆ")
        planting_terms = ("plant", "sow", "seed", "transplant", "spacing", "बुवाई", "बोए", "ಬಿತ್ತನೆ")
        weather_terms = ("weather", "rain", "temperature", "humidity", "मौसम", "बारिश", "हवामान", "ಮಳೆ")
        if greeting:
            answer = ("Hello. " + (f"I can discuss {crop_name} or your current crop matches. " if crop_name else "I can discuss crop selection or field planning. ")
                      + "Ask for a crop plan, irrigation, pest diagnosis, soil/NPK interpretation, market planning, weather, or ROI; include the crop and symptoms/values for a specific answer.")
        elif any(term in message for term in irrigation_terms):
            answer = (
                f"{('For ' + crop_name + ', ' ) if crop_name else ''}irrigation should follow crop stage, soil moisture and local weather—not a fixed daily quantity. "
                "Check the root-zone soil: irrigate when the permitted deficit is reached rather than watering by calendar alone; avoid standing water and wetting foliage in cool or humid conditions. "
                "For drip, inspect emitter flow and clogging and keep the system's pressure and schedule within manufacturer/local guidance. "
                "Share crop, growth stage, soil type and today's weather for a more specific schedule."
            )
        elif any(term in message for term in pest_terms):
            answer = (
                f"{('For ' + crop_name + ', ' ) if crop_name else ''}identify the affected plant part, symptom pattern, timing and whether the damage is clustered or spreading. "
                "Check both leaf surfaces and stems, look for insects/frass/webbing or lesions, and isolate a clear photo or description. "
                "Do not apply a pesticide without identifying the pest or disease; avoid blanket sprays, follow the approved label and local agricultural extension guidance, and wear required protective equipment."
            )
        elif any(term in message for term in soil_terms):
            answer = (
                f"{(crop_name + ': ' ) if crop_name else ''}Soil pH, N/P/K and texture need to be interpreted together. "
                "A soil test is the specific basis for nutrient decisions; dataset N/P/K values are observed features and are not fertilizer doses. "
                "Send your soil-test values, units and target crop, and I can explain whether values are low/high relative to the test report—but product and application rate should be confirmed locally."
            )
        elif any(term in message for term in market_terms):
            answer = (
                f"{('For ' + crop_name + ', ' ) if crop_name else ''}use recent mandi prices, grade/quality deductions, transport, storage and local demand—not this app's recommendation—as the selling basis. "
                "Compare at least the nearest 2–3 markets and their arrival/price reports, and include losses, commissions and transport in net revenue. "
                "Share crop, location and intended selling period for a structured market-check checklist."
            )
        elif any(term in message for term in planting_terms):
            answer = (
                f"{('For ' + crop_name + ', ' ) if crop_name else ''}a planting plan needs crop variety, local season/rainfall, soil type, irrigation availability and seed source. "
                "I can give a checklist covering land preparation, seed treatment, spacing and irrigation timing, but sowing dates and varieties should be confirmed against the local extension calendar."
            )
        elif any(term in message for term in weather_terms):
            location = ", ".join(part for part in (question.place, question.region, question.country) if part)
            answer = (
                f"{location + ': ' if location else ''}For field decisions, use the Live weather page for current temperature, humidity and rain forecast. "
                "Weather data is not calibrated into the crop model; interpret it as operational context. "
                "Share the exact location/date and whether you need irrigation, sowing or harvest guidance."
            )
        else:
            answer = (
                f"I need one specific detail to answer accurately: \"{question.message}\". "
                f"{('The active crop is ' + crop_name + '. ' ) if crop_name else 'Please name a crop. '}"
                "Tell me the crop, growth stage/field condition, location (optional), and the exact desired outcome "
                "(for example diagnosis, irrigation schedule, planting checklist, market comparison or ROI). "
                "I will keep safety-critical agricultural advice general and recommend local extension confirmation."
            )
    return {"answer": answer}