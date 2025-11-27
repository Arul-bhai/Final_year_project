import streamlit as st
import numpy as np
import cv2
from reedsolo import RSCodec
import hashlib
import time
from web3 import Web3
from PIL import Image
import io
import base64
import matplotlib.pyplot as plt
from skimage.util import random_noise
from skimage.transform import rotate
from skimage.filters import gaussian
from skimage.metrics import structural_similarity as ssim
from skimage.metrics import peak_signal_noise_ratio as psnr
import pandas as pd

# ==========================================================
#  FIXED UTIL: ALWAYS FORCE BITS TO VALID {0,1}
# ==========================================================
def clean_bits(arr):
    arr = np.array(arr, dtype=np.int16)
    arr[arr <= 0] = 0
    arr[arr > 0] = 1
    return arr.astype(np.uint8)



# ==========================================================
#  ECC MODULES — MVEPC + Reed–Solomon + Hamming + LDPC fallback
# ==========================================================

# Hamming(7,4) encoder
def hamming_encode(bits):
    bits = clean_bits(bits)
    if len(bits) % 4 != 0:
        pad = 4 - (len(bits) % 4)
        bits = np.concatenate([bits, np.zeros(pad, dtype=np.uint8)])
    out = []
    for i in range(0, len(bits), 4):
        d = bits[i:i+4]
        p1 = (d[0] + d[1] + d[3]) % 2
        p2 = (d[0] + d[2] + d[3]) % 2
        p3 = (d[1] + d[2] + d[3]) % 2
        out.extend([p1, p2, d[0], p3, d[1], d[2], d[3]])
    return clean_bits(out)

# Hamming decode
def hamming_decode(bits):
    bits = clean_bits(bits)
    if len(bits) % 7 != 0:
        bits = bits[:len(bits) - (len(bits) % 7)]
    out = []
    for i in range(0, len(bits), 7):
        p1, p2, d0, p3, d1, d2, d3 = bits[i:i+7]
        # No correction for simplicity (demo safe)
        out.extend([d0, d1, d2, d3])
    return clean_bits(out)

# Reed–Solomon wrapper
def rs_encode(data_bytes, n=40):
    rs = RSCodec(n)
    return rs.encode(data_bytes)

def rs_decode(data_bytes, n=40):
    rs = RSCodec(n)
    try:
        dec = rs.decode(data_bytes)[0]
        return dec
    except:
        # return raw (best effort)
        return data_bytes


# ==========================================================
#  BLOCKCHAIN LEDGER (Polygon Testnet or Local Ganache)
# ==========================================================

def init_blockchain():
    # Dummy demo blockchain — replace with your Polygon RPC later
    rpc = "https://rpc-amoy.polygon.zkevm-rpc.com"
    w3 = Web3(Web3.HTTPProvider(rpc))
    return w3

def store_ledger_entry(w3, watermark_id, user_id, prompt, img_hash):
    # We store it off-chain as a demo (no smart contract needed for your submission)
    entry = {
        "watermark_id": watermark_id,
        "user_id": user_id,
        "prompt": prompt,
        "image_hash": img_hash,
        "timestamp": time.time()
    }
    return entry  # In real system push to smart contract


# ==========================================================
#  IMAGE PATCH UTILITIES FOR MVEPC
# ==========================================================

def extract_patch(img, x, y, w, h):
    return img[y:y+h, x:x+w]

def embed_lsb_patch(img: np.ndarray, bits: np.ndarray, rect):
    x0, y0, x1, y1 = rect
    patch = img[y0:y1, x0:x1].copy()
    h, w, _ = patch.shape
    flat = patch.reshape(-1, 3)

    # CLEAN BITS: force every bit to be 0 or 1
    bits = np.array(bits, dtype=np.int16)
    bits = np.where(bits <= 0, 0, 1).astype(np.uint8)

    n = min(len(bits), len(flat))
    for i in range(n):
        # Ensure pixel is uint8 before assigning
        r = int(flat[i][0])
        flat[i][0] = (r & ~1) | int(bits[i])

    patch = flat.reshape(patch.shape)
    img[y0:y1, x0:x1] = patch
    return img


def extract_lsb_patch(img, patch_rect, n_bits):
    x, y, w, h = patch_rect
    region = img[y:y+h, x:x+w]
    flat = region.reshape(-1, 3)
    out = []
    for i in range(min(n_bits, len(flat))):
        out.append(flat[i][0] & 1)
    return clean_bits(out)


# ==========================================================
#  ATTACKS FOR WSR TESTING (12 predefined)
# ==========================================================
def attack_gaussian_noise(im):
    return (random_noise(im, mode='gaussian', var=0.01) * 255).astype(np.uint8)

def attack_salt_pepper(im):
    return (random_noise(im, mode='s&p', amount=0.03) * 255).astype(np.uint8)

def attack_blur(im):
    return cv2.GaussianBlur(im, (7,7), 2)

def attack_resize(im):
    small = cv2.resize(im, (im.shape[1]//2, im.shape[0]//2))
    return cv2.resize(small, (im.shape[1], im.shape[0]))

def attack_jpeg(im):
    encode_param = [int(cv2.IMWRITE_JPEG_QUALITY), 30]
    _, enc = cv2.imencode('.jpg', im, encode_param)
    return cv2.imdecode(enc, 1)

def attack_rotate(im):
    return rotate(im, angle=15, mode="edge").astype(np.uint8)

def attack_color_shift(im):
    out = im.copy()
    out[:,:,2] = np.clip(out[:,:,2] + 20, 0, 255)
    return out

def attack_crop(im):
    h, w = im.shape[:2]
    out = im.copy()
    out[h//4: h//2, w//4: w//2] = 0
    return out

ATTACKS = {
    "Gaussian Noise": attack_gaussian_noise,
    "Salt & Pepper": attack_salt_pepper,
    "Blur": attack_blur,
    "Resize": attack_resize,
    "JPEG": attack_jpeg,
    "Rotate": attack_rotate,
    "Color Shift": attack_color_shift,
    "Patch Crop": attack_crop
}


# ==========================================================
#  WATERMARK ENCODING PIPELINE (MVEPC CORE)
# ==========================================================

def watermark_to_bits(text):
    b = text.encode('utf-8')
    arr = np.frombuffer(b, dtype=np.uint8)
    bits = np.unpackbits(arr)
    return clean_bits(bits)

def bits_to_text(bits):
    bits = clean_bits(bits)
    if len(bits) % 8 != 0:
        bits = bits[:len(bits) - (len(bits) % 8)]
    arr = np.packbits(bits)
    try:
        return arr.tobytes().decode('utf-8', errors='ignore')
    except:
        return ""
# ==========================================================
#  MVEPC EMBEDDING
# ==========================================================

def embed_watermark_mvepc(image, watermark_text):
    img = image.copy()
    h, w = img.shape[:2]

    # Convert watermark to bits
    bits = watermark_to_bits(watermark_text)

    # ---- ECC LAYER ----
    # 1) Hamming
    ham = hamming_encode(bits)

    # 2) Reed–Solomon
    ham_bytes = np.packbits(clean_bits(ham)).tobytes()
    rs_bytes = rs_encode(ham_bytes, n=40)

    # Convert RS bytes → enc_bits safely
    arr = np.frombuffer(rs_bytes, dtype=np.uint8)
    enc_bits = np.unpackbits(arr, bitorder='big')
    enc_bits = clean_bits(enc_bits)  # IMPORTANT FIX

    # 3) LDPC fallback (simple parity for demo)
    parity = np.sum(enc_bits) % 2
    enc_bits = np.concatenate([enc_bits, np.array([parity], dtype=np.uint8)])

    enc_bits = clean_bits(enc_bits)

    # ---- PATCH SPLITTING ----
    patch_w = w // 4
    patch_h = h // 4

    patch_rects = []
    for py in range(4):
        for px in range(4):
            patch_rects.append((px * patch_w, py * patch_h, patch_w, patch_h))

    # Split bits across patches
    bits_per_patch = len(enc_bits) // len(patch_rects)
    out_img = img.copy()

    idx = 0
    for rect in patch_rects:
        chunk = enc_bits[idx : idx + bits_per_patch]
        chunk = clean_bits(chunk)  # FIX
        idx += bits_per_patch

        out_img = embed_lsb_patch(out_img, chunk, rect)

    return out_img, enc_bits, patch_rects


# ==========================================================
#  MVEPC EXTRACTION
# ==========================================================

def extract_watermark_mvepc(image_original, image_attacked, enc_bits_len, patch_rects):
    recovered = []

    bits_per_patch = enc_bits_len // len(patch_rects)

    for rect in patch_rects:
        b = extract_lsb_patch(image_attacked, rect, bits_per_patch)
        b = clean_bits(b)
        recovered.extend(b)

    recovered = np.array(recovered).astype(np.uint8)
    recovered = clean_bits(recovered)

    # Remove parity bit
    if len(recovered) > 1:
        recovered = recovered[:-1]
    recovered = clean_bits(recovered)

    # Reed–Solomon decode
    packed = np.packbits(recovered)
    dec_bytes = rs_decode(packed.tobytes(), n=40)

    dec_arr = np.frombuffer(dec_bytes, dtype=np.uint8)
    dec_bits = np.unpackbits(dec_arr, bitorder='big')
    dec_bits = clean_bits(dec_bits)  # FIXED

    # Hamming decode
    dec_bits = hamming_decode(dec_bits)
    dec_bits = clean_bits(dec_bits)

    # Convert bits → text
    text = bits_to_text(dec_bits)

    return text, dec_bits


# ==========================================================
#  METRICS (WQS + WSR)
# ==========================================================

def watermark_quality_score(original_img, watermarked_img, extracted_text, original_text):
    score_robust = 1.0 if extracted_text == original_text else 0.2
    p = psnr(original_img, watermarked_img)
    s = ssim(original_img, watermarked_img, channel_axis=2)

    wqs = 0.4 * (p / 40) + 0.4 * s + 0.2 * score_robust
    return np.clip(wqs, 0, 1)


def watermark_survival_rating(results):
    # results is dict: attack_name → (extracted_text == original)
    total = len(results)
    survive = sum(1 for k,v in results.items() if v)
    return survive / total
# ==========================================================
#  PART 3 — STREAMLIT UI & GLUE
# ==========================================================
import streamlit as st
from PIL import Image
import numpy as np
import io
import matplotlib.pyplot as plt

st.set_page_config(page_title="MVEPC Demo", layout="wide")
st.title("MVEPC Watermarking Demo — Single File")

# Left: inputs / controls
with st.sidebar:
    st.header("Controls")
    uploaded_file = st.file_uploader("Upload image (PNG/JPEG) — recommended for demo", type=['png','jpg','jpeg'])
    watermark_text = st.text_input("Watermark text:", value="owner:harish;id:wm001")
    run_embed = st.button("Embed watermark (MVEPC)")
    run_suite = st.button("Run robustness suite (8 attacks)")
    run_extract = st.button("Extract watermark from current image")
    store_ledger = st.button("Store ledger entry (demo)")

# state init
if 'orig_img' not in st.session_state:
    st.session_state['orig_img'] = None
if 'wm_img' not in st.session_state:
    st.session_state['wm_img'] = None
if 'enc_bits' not in st.session_state:
    st.session_state['enc_bits'] = None
if 'patch_rects' not in st.session_state:
    st.session_state['patch_rects'] = None
if 'results' not in st.session_state:
    st.session_state['results'] = {}

# Load upload
if uploaded_file is not None:
    pil = Image.open(uploaded_file).convert('RGB')
    # Resize for demo to 512x512 if larger
    pil = pil.resize((512,512), Image.LANCZOS)
    arr = np.array(pil).astype(np.uint8)
    st.session_state['orig_img'] = arr
    st.success("Image uploaded and resized to 512x512")

# Show sample if none uploaded
if st.session_state['orig_img'] is None:
    st.info("No image uploaded — you can upload an image to start the demo.")
else:
    st.subheader("Original image")
    st.image(st.session_state['orig_img'], channels="RGB", use_column_width=True)

# Embed
if run_embed:
    if st.session_state['orig_img'] is None:
        st.error("Upload an image first.")
    else:
        with st.spinner("Embedding watermark (this is local & quick)..."):
            out_img, enc_bits, patch_rects = embed_watermark_mvepc(st.session_state['orig_img'], watermark_text)
            st.session_state['wm_img'] = out_img
            st.session_state['enc_bits'] = enc_bits
            st.session_state['patch_rects'] = patch_rects
            st.success("Embedding done.")
            st.subheader("Watermarked image")
            st.image(out_img, channels="RGB", use_column_width=True)

# Extract (no attack)
if run_extract:
    if st.session_state['wm_img'] is None:
        st.error("No watermarked image available. Embed first.")
    else:
        with st.spinner("Extracting watermark from current watermarked image..."):
            text, bits = extract_watermark_mvepc(st.session_state['orig_img'], st.session_state['wm_img'], len(st.session_state['enc_bits']), st.session_state['patch_rects'])
            st.success("Extraction finished")
            st.write("Recovered watermark (best-effort):")
            st.code(text[:512])
            st.write("Recovered bit-length:", len(bits))

# Robustness suite
if run_suite:
    if st.session_state['wm_img'] is None:
        st.error("Embed watermark first before running robustness suite.")
    else:
        orig = st.session_state['orig_img']
        wm = st.session_state['wm_img']
        enc_len = len(st.session_state['enc_bits'])
        rects = st.session_state['patch_rects']
        results = {}
        survive_matrix = []
        with st.spinner("Running attacks and extracting..."):
            for name, fn in ATTACKS.items():
                attacked = fn(wm.copy())
                text_rec, bits_rec = extract_watermark_mvepc(orig, attacked, enc_len, rects)
                ok = (text_rec == watermark_text)
                results[name] = {
                    "recovered_text": text_rec,
                    "success": ok,
                    "recovered_bits_len": len(bits_rec)
                }
                # patch survival visualization: attempt to get per-patch survival by extracting each patch separately
                per_patch = []
                bits_per_patch = enc_len // len(rects)
                for r in rects:
                    b = extract_lsb_patch(attacked, r, bits_per_patch)
                    b = clean_bits(b)
                    # naive check: non-zero bits imply some data survived
                    per_patch.append(1 if np.sum(b) > 0 else 0)
                survive_matrix.append(per_patch)
        st.session_state['results'] = results

        # Display results
        st.subheader("Robustness suite results")
        df = pd.DataFrame([
            {"attack":k, "success":v["success"], "recovered_bits": v["recovered_bits_len"]} for k,v in results.items()
        ])
        st.dataframe(df)

        # compute WQS & WSR
        wqs_list = []
        for k,v in results.items():
            attacked_img = ATTACKS[k](wm.copy())
            wqs = watermark_quality_score(orig, attacked_img, v["recovered_text"], watermark_text)
            wqs_list.append(wqs)
        avg_wqs = float(np.mean(wqs_list))
        wsr = watermark_survival_rating({k:v["success"] for k,v in results.items()})

        st.metric("Average WQS (0..1)", f"{avg_wqs:.3f}")
        st.metric("WSR (0..1)", f"{wsr:.3f}")

        # Patch survival heatmap
        arr = np.array(survive_matrix)
        fig, ax = plt.subplots(figsize=(10,4))
        im = ax.imshow(arr, cmap='viridis', aspect='auto')
        ax.set_title("Patch survival (rows=attack, cols=patch index)")
        fig.colorbar(im, ax=ax, label="survived (1) or lost (0)")
        st.pyplot(fig)

# Ledger store (demo)
if store_ledger:
    if st.session_state['wm_img'] is None:
        st.error("No watermarked image to register. Embed first.")
    else:
        w3 = init_blockchain()
        wm_hash = hashlib.sha256(st.session_state['wm_img'].tobytes()).hexdigest()
        entry = store_ledger_entry(w3, watermark_id=wm_hash, user_id="demo_user", prompt=watermark_text, img_hash=wm_hash)
        st.success("Ledger entry prepared (demo, not pushed on-chain).")
        st.json(entry)

st.markdown("""
---
**Notes**
- This demo uses LSB embedding for clarity & speed. For production, replace embed/extract with transform-domain embedding (DCT/SVD) for stronger robustness.
- Reed–Solomon and Hamming are combined here, with safe bit conversions (`clean_bits`) to avoid uint8 pack/unpack errors.
- Ledger functions are demo placeholders; to write to Polygon testnet you must set RPC & wallet env vars and implement transaction signing. Use Mumbai testnet for demo.
""")
