import base64
import json
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(r"C:\ASHBORN\majorproject\CivicSense-AI-Based-Citizen-Complaint-Analyzer")
sys.path.insert(0, str(ROOT))

from app import run_pipeline
from civic_sense import database
from civic_sense.config import SOURCES
from civic_sense.image_analyzer import analyze_image

UPLOADS = ROOT / "static" / "uploads"

# Pre-analyze all 13 realistic PCU images once with OpenCLIP + Laplacian + dHash
IMAGE_CATALOG = [
    "pcu_basement_parking_dark.jpg",
    "pcu_broken_benches.jpg",
    "pcu_canteen_hygiene.jpg",
    "pcu_chipped_tiles.jpg",
    "pcu_electrical_panel_exposed.jpg",
    "pcu_elevator_sparking.jpg",
    "pcu_fire_extinguisher_expired.jpg",
    "pcu_hostel_geyser.jpg",
    "pcu_lab_computers_error.jpg",
    "pcu_projector_broken.jpg",
    "pcu_washroom_leak.jpg",
    "pcu_water_cooler_dirty.jpg",
    "pcu_water_seepage.jpg",
]

# Diverse, realistic PCU campus complaints paired with matching PCU photo evidence
NEW_PCU_COMPLAINTS = [
    # --- A Block ---
    ("Basement parking lights out & waterlogging", "Underground basement parking under A Block is pitch dark with water puddles reflecting dim tube lights near pillar 4.", "A Block", "Basement / Parking", "A Block Basement", "Parking Bay 4", "pcu_basement_parking_dark.jpg"),
    ("Broken wooden desk bench in Room 204", "Wooden desk bench in A Block Room 204 has a bent metal frame and protruding bolts making it unsafe for students.", "A Block", "2nd Floor", "Room 204", "Lecture Hall Wing", "pcu_broken_benches.jpg"),
    ("CS Lab 3 computers showing boot error", "Multiple desktop PCs in A Block CS Lab 3 are stuck on a BIOS boot error screen with tangled LAN cables underneath.", "A Block", "1st Floor", "CS Lab 3", "Computing Wing", "pcu_lab_computers_error.jpg"),
    ("Exposed wires & scorch marks in A Block panel", "Open electrical distribution switchboard on A Block 2nd floor corridor has exposed copper wires and dark scorch marks near breaker.", "A Block", "2nd Floor", "Corridor Panel 2B", "East Corridor", "pcu_electrical_panel_exposed.jpg"),
    ("Projector HDMI port damaged in Room 302", "Ceiling-mounted classroom projector in A Block Room 302 has a damaged HDMI port and flickers continuously.", "A Block", "3rd Floor", "Room 302", "Smart Classroom", "pcu_projector_broken.jpg"),

    # --- B Block ---
    ("Expired fire extinguisher on B Block 1st floor", "Red wall-mounted fire extinguisher in B Block 1st floor hallway has its pressure gauge in the red zone and an expired inspection tag.", "B Block", "1st Floor", "Hallway East", "Fire Safety Point", "pcu_fire_extinguisher_expired.jpg"),
    ("Chipped floor tiles outside B Block seminar hall", "Jagged chipped and cracked ceramic floor tiles outside B Block seminar hall are a tripping hazard for students.", "B Block", "Ground Floor", "Seminar Hall Lobby", "Main Corridor", "pcu_chipped_tiles.jpg"),
    ("Overflowing water cooler near B Block", "Stainless steel drinking water cooler in B Block 2nd floor corridor has a clogged drain tray overflowing murky water onto tiles.", "B Block", "2nd Floor", "Water Station 2", "North Corridor", "pcu_water_cooler_dirty.jpg"),
    ("Elevator sparking & grinding in B Block", "Passenger elevator in B Block is making loud grinding noises and sparking near the switchboard panel.", "B Block", "2nd Floor", "Lift Lobby", "Central Shaft", "pcu_elevator_sparking.jpg"),
    ("AI Lab monitors blank in B Block", "Three workstations in B Block AI Lab 2 have blank monitors and failing network links.", "B Block", "3rd Floor", "AI Lab 2", "Research Wing", "pcu_lab_computers_error.jpg"),

    # --- C Block ---
    ("Washroom tap & pipe leaking in C Block", "Broken pipe joint under the washbasin in C Block 1st floor gents washroom is flooding the floor.", "C Block", "1st Floor", "Gents Washroom", "West Wing", "pcu_washroom_leak.jpg"),
    ("Broken benches in C Block Room 105", "Two student desk benches in C Block Room 105 have loose bolts and tilted wooden planks.", "C Block", "1st Floor", "Room 105", "Lecture Wing", "pcu_broken_benches.jpg"),
    ("Projector blurry & cracked mount in C Block", "Classroom projector in C Block Room 208 has a loose ceiling bracket and dim unreadable display.", "C Block", "2nd Floor", "Room 208", "Sciences Wing", "pcu_projector_broken.jpg"),
    ("Fire extinguisher gauge in red in C Block", "Fire extinguisher near C Block library entrance is dusty with gauge needle in the red zone.", "C Block", "Ground Floor", "Central Library", "Library Corridor", "pcu_fire_extinguisher_expired.jpg"),

    # --- Admin Block ---
    ("Sparking switchboard near Admin Block lift", "Switchboard beside Admin Block 1st floor elevator emitted sparks and a burning smell.", "Admin Block", "1st Floor", "Lift Lobby", "Administrative Wing", "pcu_elevator_sparking.jpg"),
    ("Exposed wiring in Admin basement panel", "Main electrical panel in Admin Block basement has loose exposed wires and burn marks.", "Admin Block", "Basement / Parking", "Utility Room", "Basement", "pcu_electrical_panel_exposed.jpg"),
    ("Admin basement parking completely dark", "Underground faculty & visitor parking under Admin Block has dim flickering lights and water puddles.", "Admin Block", "Basement / Parking", "Admin Parking", "Ramp Area", "pcu_basement_parking_dark.jpg"),

    # --- Girls Hostel ---
    ("Hostel geyser copper pipe leaking", "Corroded copper pipe on the hot water geyser in Girls Hostel 2nd floor bathroom wing is leaking continuously.", "Girls Hostel", "2nd Floor", "Bathroom Wing 2", "Residential Wing", "pcu_hostel_geyser.jpg"),
    ("Ceiling water seepage in Room 304", "Heavy brown water seepage and peeling paint on the ceiling of Girls Hostel Room 304 after rain.", "Girls Hostel", "3rd Floor", "Room 304", "North Wing", "pcu_water_seepage.jpg"),
    ("Overflowing water cooler in Girls Hostel", "Drinking water cooler on Girls Hostel 1st floor has a choked drain spilling water across the corridor.", "Girls Hostel", "1st Floor", "Corridor Cooler", "Common Area", "pcu_water_cooler_dirty.jpg"),
    ("Cracked corridor tiles in Girls Hostel", "Broken and chipped floor tiles near Girls Hostel ground floor staircase.", "Girls Hostel", "Ground Floor", "Staircase Lobby", "Ground Wing", "pcu_chipped_tiles.jpg"),

    # --- Boys Hostel ---
    ("Boys Hostel geyser not heating & leaking", "Geyser in Boys Hostel 3rd floor common bathroom is leaking water and failing to heat.", "Boys Hostel", "3rd Floor", "Bathroom Wing 3", "Residential Wing", "pcu_hostel_geyser.jpg"),
    ("Ceiling dampness & seepage in Boys Hostel", "Water seepage dripping from the ceiling onto study tables in Boys Hostel Room 402.", "Boys Hostel", "4th Floor", "Room 402", "East Wing", "pcu_water_seepage.jpg"),
    ("Washroom pipe burst in Boys Hostel", "Washroom drainage pipe leaking heavily onto tiles in Boys Hostel 1st floor.", "Boys Hostel", "1st Floor", "Washroom Block", "South Wing", "pcu_washroom_leak.jpg"),
    ("Exposed corridor junction box in Boys Hostel", "Open electrical switchboard box on Boys Hostel 2nd floor has loose hanging wires.", "Boys Hostel", "2nd Floor", "Corridor Panel", "Main Hallway", "pcu_electrical_panel_exposed.jpg"),

    # --- Central Canteen & Cafeteria ---
    ("Unhygienic plates & flies at Central Canteen", "Steel plates and serving counters at Central Canteen have greasy residue and houseflies near open food.", "Central Canteen", "Ground Floor", "Serving Counter 1", "Main Dining Hall", "pcu_canteen_hygiene.jpg"),
    ("Overflowing water cooler at Central Canteen", "Drinking water cooler beside Central Canteen dining hall is overflowing onto the floor.", "Central Canteen", "Ground Floor", "Water Station", "Dining Area", "pcu_water_cooler_dirty.jpg"),
    ("Greasy uncleaned tables at Cafeteria", "Cafeteria snack counter tables are uncleaned with spilled food and dirty trays.", "Cafeteria", "Ground Floor", "Snack Counter", "Student Food Court", "pcu_canteen_hygiene.jpg"),
    ("Broken floor tiles near Cafeteria entrance", "Chipped ceramic tiles at Cafeteria entrance causing students to trip while carrying trays.", "Cafeteria", "Ground Floor", "Entrance", "Food Court", "pcu_chipped_tiles.jpg"),

    # --- Lawns & Main Gates (text + GIS coverage) ---
    ("Streetlight out near Main Gate 1", "Floodlight pole near Main Gate 1 (Entry) on Mohitewadi Road is completely dark at night.", "Main Gate 1 (Entry)", "Ground Floor", "Entry Boom Barrier", "Mohitewadi Road", None),
    ("Vehicles blocking Main Gate 2 exit lane", "Unauthorized auto-rickshaws parked right outside Main Gate 2 (Exit) blocking student shuttle buses.", "Main Gate 2 (Exit)", "Ground Floor", "Exit Checkpoint", "Sate Approach", None),
    ("Sprinkler pipe leak soaking Lawn 1 footpath", "Broken sprinkler pipe joint beside Lawn 1 is flooding the pedestrian walkway.", "Lawn 1", "Ground Floor", "East Quad", "Walkway", "pcu_washroom_leak.jpg"),
    ("Garden bollard light wire exposed at Lawn 2", "Bent garden bollard light pole in Lawn 2 has exposed electrical wires.", "Lawn 2", "Ground Floor", "West Quad", "Garden Path", "pcu_electrical_panel_exposed.jpg"),
    ("Stray dogs & broken glass near Sports Lawn", "Pack of stray dogs and scattered broken glass bottles near Sports Lawn basketball court.", "Sports Lawn", "Ground Floor", "Basketball Court", "Sports Complex", None),
]


def main():
    now = datetime.now()
    img_cache = {}
    for fname in IMAGE_CATALOG:
        fpath = UPLOADS / fname
        if fpath.exists():
            b64 = "data:image/jpeg;base64," + base64.b64encode(fpath.read_bytes()).decode()
            res = analyze_image(b64, category="", description=fname)
            # Remove the temporary duplicate created by analyze_image() and point to canonical pcu_*.jpg
            if res.get("filename") and res["filename"] != fname:
                tmp = UPLOADS / res["filename"]
                if tmp.exists():
                    tmp.unlink()
            res["filename"] = fname
            res["image_url"] = f"/static/uploads/{fname}"
            img_cache[fname] = res

    inserted = 0
    for idx, (title, desc, ward, floor, room, sub_loc, img_name) in enumerate(NEW_PCU_COMPLAINTS):
        created_at = (now - timedelta(hours=random.randint(1, 140))).isoformat(timespec="seconds")
        source = random.choice(SOURCES)

        # Run real pipeline without duplicating image files on disk
        res = run_pipeline(title, desc, ward, source, created_at=created_at,
                           floor=floor, room_number=room, sub_location=sub_loc, image_file=None)

        img_url = ""
        img_json = ""
        if img_name and img_name in img_cache:
            meta = dict(img_cache[img_name])
            img_url = meta["image_url"]
            img_json = json.dumps(meta)

        database.insert_complaint({
            "source": source,
            "ward": ward,
            "floor": floor,
            "room_number": room,
            "sub_location": sub_loc,
            "category": res["category"],
            "title": title,
            "description": desc,
            "priority": res["priority"],
            "confidence": res["confidence"],
            "is_duplicate": res["is_duplicate"],
            "duplicate_of": res["duplicate_of"],
            "is_suspicious": res["is_suspicious"],
            "suspicion_score": res["suspicion_score"],
            "suspicion_reason": res["suspicion_reason"],
            "lat": res["lat"],
            "lon": res["lon"],
            "image_url": img_url,
            "image_analysis": img_json,
            "geo_source": res["geo_source"],
            "created_at": created_at,
        })
        inserted += 1

    print(f"Inserted {inserted} new realistic PCU complaints with photographic evidence. Total DB count: {database.complaint_count()}")


if __name__ == "__main__":
    main()
