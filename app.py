import datetime
import html
import io
import json
import os
import re
import zipfile

import geojson
import pydeck as pdk
import pygeomag
import streamlit as st
from PIL import ExifTags, Image as PillowImage, ImageOps

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:
    pillow_heif = None

try:
    import rawpy
except ImportError:
    rawpy = None

st.set_page_config(page_title="Naturalist Hive Photo Log", layout="wide")
st.title("Naturalist Hive Photo Log")
st.caption("Create a .zip package (original photos + .geojson) or view one on a map.")

PHOTO_EXTS = (".jpg", ".jpeg", ".png", ".heic", ".heif", ".dng", ".webp", ".tif", ".tiff")
GPS_TAGS = {v: k for k, v in ExifTags.GPSTAGS.items()}
EXIF_TAGS = {v: k for k, v in ExifTags.TAGS.items()}


def _to_float(val):
    if val is None:
        return None
    if hasattr(val, "numerator") and hasattr(val, "denominator"):
        return float(val.numerator) / float(val.denominator) if val.denominator else None
    if isinstance(val, tuple) and len(val) == 2:
        return float(val[0]) / float(val[1]) if val[1] else None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _dms_to_deg(dms, ref):
    if not dms or len(dms) != 3 or not ref:
        return None
    d, m, s = (_to_float(x) for x in dms)
    if None in (d, m, s):
        return None
    sign = -1.0 if str(ref).upper() in ("W", "S") else 1.0
    return sign * (d + m / 60.0 + s / 3600.0)


def open_image(raw_bytes, filename):
    if filename.lower().endswith(".dng"):
        if rawpy is None:
            raise RuntimeError("Install rawpy for DNG previews.")
        with rawpy.imread(io.BytesIO(raw_bytes)) as raw:
            return PillowImage.fromarray(raw.postprocess(use_camera_wb=True))
    return PillowImage.open(io.BytesIO(raw_bytes))


def make_preview_bytes(pil_img, quality=82):
    img = ImageOps.exif_transpose(pil_img)
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def extract_exif(pil_img):
    out = {"timestamp_iso": None, "gps": {}}
    try:
        exif = pil_img.getexif()
    except Exception:
        return out
    if not exif:
        return out

    dt_raw = exif.get(EXIF_TAGS.get("DateTimeOriginal")) or exif.get(EXIF_TAGS.get("DateTime"))
    dt_obj = None
    if dt_raw:
        try:
            dt_obj = datetime.datetime.strptime(str(dt_raw).strip(), "%Y:%m:%d %H:%M:%S")
            offset = exif.get(EXIF_TAGS.get("OffsetTimeOriginal")) or exif.get(EXIF_TAGS.get("OffsetTime"))
            if offset:
                m = re.match(r"^([+-])(\d{2}):?(\d{2})$", str(offset).strip())
                if m:
                    sign = 1 if m.group(1) == "+" else -1
                    tz = datetime.timezone(sign * datetime.timedelta(hours=int(m.group(2)), minutes=int(m.group(3))))
                    dt_obj = dt_obj.replace(tzinfo=tz)
            out["timestamp_iso"] = dt_obj.isoformat()
        except ValueError:
            pass

    try:
        gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo) or {}
    except Exception:
        gps_ifd = exif.get(EXIF_TAGS.get("GPSInfo")) or {}
        if not isinstance(gps_ifd, dict):
            gps_ifd = {}

    lat = _dms_to_deg(gps_ifd.get(GPS_TAGS.get("GPSLatitude")), gps_ifd.get(GPS_TAGS.get("GPSLatitudeRef")))
    lon = _dms_to_deg(gps_ifd.get(GPS_TAGS.get("GPSLongitude")), gps_ifd.get(GPS_TAGS.get("GPSLongitudeRef")))
    if lat is not None and lon is not None:
        out["gps"]["latitude"] = round(lat, 6)
        out["gps"]["longitude"] = round(lon, 6)

    alt = _to_float(gps_ifd.get(GPS_TAGS.get("GPSAltitude")))
    if alt is not None:
        if gps_ifd.get(GPS_TAGS.get("GPSAltitudeRef")) == 1:
            alt = -abs(alt)
        out["gps"]["altitude_m"] = round(alt, 2)

    heading = _to_float(gps_ifd.get(GPS_TAGS.get("GPSImgDirection")))
    ref = str(gps_ifd.get(GPS_TAGS.get("GPSImgDirectionRef")) or "").upper()
    if heading is not None:
        out["gps"]["heading_ref"] = ref or None
        if ref == "T":
            out["gps"]["true_heading_deg"] = round(heading, 2)
        elif ref == "M" and lat is not None and lon is not None:
            try:
                naive_dt = dt_obj.replace(tzinfo=None) if dt_obj else datetime.datetime.now()
                dec_year = pygeomag.calculate_decimal_year(naive_dt)
                decl = pygeomag.GeoMag().calculate(glat=lat, glon=lon, alt=(alt or 0.0) / 1000.0, time=dec_year).d
                out["gps"]["magnetic_heading_deg"] = round(heading, 2)
                out["gps"]["true_heading_deg"] = round(heading + decl, 2)
            except Exception:
                out["gps"]["magnetic_heading_deg"] = round(heading, 2)

    return out


def build_package_zip(place_label, items, files_by_name):
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", (place_label or "").strip()).strip("_") or "photo_log"
    base = f"{slug}_{stamp}"

    features = []
    for item in items:
        gps = item["exif"].get("gps", {})
        lat, lon = gps.get("latitude"), gps.get("longitude")
        geom = geojson.Point((float(lon), float(lat))) if (lat is not None and lon is not None) else None
        props = {
            "photo_number": item["photo_number"],
            "place_label": place_label,
            "file_name": item["file_name"],
            "archive_path": f"photos/{item['file_name']}",
            "timestamp_iso": item["exif"].get("timestamp_iso"),
            "direct_observations": item["exif"],
            "story_log": item["notes"],
        }
        features.append(geojson.Feature(id=f"photo_{item['photo_number']}", geometry=geom, properties=props))

    fc = geojson.FeatureCollection(features)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{base}.geojson", json.dumps(fc, indent=2))
        for name, raw in files_by_name.items():
            zf.writestr(f"photos/{name}", raw)
    return buf.getvalue(), f"{base}.zip"


def load_package(uploaded):
    raw = uploaded.getvalue()
    photos = {}
    fc = None

    if uploaded.name.lower().endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                path = info.filename.replace("\\", "/").lstrip("/")
                if ".." in path.split("/"):
                    continue
                low = path.lower()
                if low.endswith((".geojson", ".json")):
                    data = json.loads(zf.read(info).decode("utf-8"))
                    if isinstance(data, dict) and data.get("type") == "FeatureCollection":
                        fc = data
                elif low.endswith(PHOTO_EXTS):
                    data = zf.read(info)
                    photos[path] = data
                    photos[os.path.basename(path)] = data
    else:
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict) and data.get("type") == "FeatureCollection":
            fc = data
    return fc, photos


def render_viewer(fc, photos):
    features = fc.get("features") or []
    if not features:
        st.warning("No photos found in this package.")
        return

    points = []
    for idx, feat in enumerate(features, start=1):
        coords = (feat.get("geometry") or {}).get("coordinates")
        props = feat.get("properties") or {}
        notes = props.get("story_log") or {}
        if isinstance(coords, (list, tuple)) and len(coords) >= 2:
            num = props.get("photo_number", idx)
            points.append({
                "badge": f"#{num}",
                "photo_num": html.escape(str(num)),
                "file_name": html.escape(str(props.get("file_name") or f"photo_{num}")),
                "time": html.escape(str(props.get("timestamp_iso") or "No time")),
                "comments": html.escape(str(notes.get("comments") or "-")),
                "events": html.escape(str(notes.get("notable_events") or "-")),
                "liked": html.escape(str(notes.get("liked_about_it") or "-")),
                "lon": float(coords[0]),
                "lat": float(coords[1]),
            })

    if points:
        avg_lat = sum(p["lat"] for p in points) / len(points)
        avg_lon = sum(p["lon"] for p in points) / len(points)
        scatter = pdk.Layer(
            "ScatterplotLayer",
            data=points,
            get_position=["lon", "lat"],
            get_radius=12,
            radius_min_pixels=10,
            get_fill_color=[220, 75, 55, 230],
            pickable=True,
        )
        labels = pdk.Layer(
            "TextLayer",
            data=points,
            get_position=["lon", "lat"],
            get_text="badge",
            get_size=14,
            get_pixel_offset=[14, -6],
            get_color=[20, 20, 20, 255],
            get_background_color=[255, 255, 255, 235],
        )
        deck = pdk.Deck(
            map_style="https://basemaps.cartocdn.com/gl/positron-gl-style/style.json",
            initial_view_state=pdk.ViewState(latitude=avg_lat, longitude=avg_lon, zoom=13),
            layers=[scatter, labels],
            tooltip={
                "html": "<b>Photo {photo_num}</b> ({file_name})<br/><b>Time:</b> {time}<br/><b>Notes:</b> {comments}<br/><b>Events:</b> {events}<br/><b>Liked:</b> {liked}",
                "style": {"backgroundColor": "#1f2937", "color": "#f9fafb", "fontSize": "13px"},
            },
            height=520,
        )
        st.pydeck_chart(deck, width='content')

    for idx, feat in enumerate(features, start=1):
        props = feat.get("properties") or {}
        notes = props.get("story_log") or {}
        gps = (props.get("direct_observations") or {}).get("gps") or {}
        name = props.get("file_name") or f"photo_{idx}"
        with st.expander(f"Photo {props.get('photo_number', idx)} — {name}"):
            c1, c2 = st.columns([1, 1.4])
            with c1:
                archive_path = (props.get("archive_path") or "").lstrip("/")
                raw_photo = photos.get(archive_path) or photos.get(name) or photos.get(os.path.basename(name))
                if raw_photo:
                    try:
                        st.image(make_preview_bytes(open_image(raw_photo, name)), width='content')
                    except Exception as exc:
                        st.warning(f"Preview unavailable: {exc}")
                else:
                    st.info("Load the .zip package to view the photo.")
            with c2:
                st.write("**Time:**", props.get("timestamp_iso") or "n/a")
                st.write("**GPS:**", f"{gps.get('latitude', 'n/a')}, {gps.get('longitude', 'n/a')}")
                st.write("**True heading:**", gps.get("true_heading_deg", "n/a"))
                st.write("**Comments:**", notes.get("comments") or "-")
                st.write("**Notable events:**", notes.get("notable_events") or "-")
                st.write("**What I liked:**", notes.get("liked_about_it") or "-")


tab_create, tab_view = st.tabs(["Create Package", "View Package"])

with tab_create:
    place = st.text_input("Event / Place name", placeholder="e.g. Halifax Snow Day")
    uploads = st.file_uploader(
        "Select photos",
        type=[e.lstrip(".") for e in PHOTO_EXTS],
        accept_multiple_files=True,
    )

    if uploads:
        sig = tuple((f.name, f.size) for f in uploads)
        if st.session_state.get("batch_sig") != sig:
            parsed, originals = [], {}
            for i, f in enumerate(uploads, start=1):
                raw = f.getvalue()
                fname = f.name
                if fname in originals:
                    base, ext = os.path.splitext(fname)
                    fname = f"{base}_{i}{ext}"
                originals[fname] = raw
                try:
                    img = open_image(raw, f.name)
                    exif = extract_exif(img)
                    preview = make_preview_bytes(img)
                except Exception as exc:
                    st.warning(f"Preview/EXIF skipped for {f.name}: {exc}")
                    exif, preview = {"timestamp_iso": None, "gps": {}}, None
                parsed.append({"photo_number": i, "file_name": fname, "exif": exif, "preview": preview})
            st.session_state["batch_sig"] = sig
            st.session_state["parsed"] = parsed
            st.session_state["originals"] = originals
            st.session_state.pop("zip_ready", None)

        items = []
        for item in st.session_state["parsed"]:
            i = item["photo_number"]
            gps = item["exif"].get("gps", {})
            with st.expander(f"Photo {i} — {item['file_name']}", expanded=True):
                c1, c2 = st.columns([1, 1.4])
                with c1:
                    if item["preview"]:
                        st.image(item["preview"], width='content')
                    st.caption(
                        f"Time: {item['exif'].get('timestamp_iso') or 'n/a'} | "
                        f"GPS: {gps.get('latitude', 'n/a')}, {gps.get('longitude', 'n/a')} | "
                        f"Heading: {gps.get('true_heading_deg', 'n/a')}"
                    )
                with c2:
                    comments = st.text_area("Comments (include temp/weather if you like)", key=f"c_{sig}_{i}")
                    events = st.text_input("Notable events", key=f"e_{sig}_{i}")
                    liked = st.text_input("What I liked", key=f"l_{sig}_{i}")
            items.append({
                "photo_number": i,
                "file_name": item["file_name"],
                "exif": item["exif"],
                "notes": {
                    "comments": comments.strip(),
                    "notable_events": events.strip(),
                    "liked_about_it": liked.strip(),
                },
            })

        if st.button("Build .zip Package", type="primary"):
            zip_bytes, zip_name = build_package_zip(place, items, st.session_state["originals"])
            st.session_state["zip_ready"] = (zip_bytes, zip_name)

        if "zip_ready" in st.session_state:
            zip_bytes, zip_name = st.session_state["zip_ready"]
            st.download_button(f"Download {zip_name}", data=zip_bytes, file_name=zip_name, mime="application/zip")

with tab_view:
    pkg = st.file_uploader("Upload a .zip package (or .geojson)", type=["zip", "geojson", "json"])
    if pkg:
        fc, photos = load_package(pkg)
        if fc:
            render_viewer(fc, photos)
        else:
            st.error("Could not find a GeoJSON FeatureCollection in that file.")
