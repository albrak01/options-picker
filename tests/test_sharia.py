from app import sharia


def test_sic_based_screen():
    assert sharia.screen({"name": "First Bank Corp", "sic_code": "6022", "sic_description": "STATE COMMERCIAL BANKS"})["status"] == "non_compliant"
    assert sharia.screen({"name": "Boston Beer Co", "sic_code": "2082", "sic_description": "MALT BEVERAGES"})["status"] == "non_compliant"
    assert sharia.screen({"name": "Marriott", "sic_code": "7011", "sic_description": "HOTELS & MOTELS"})["status"] == "doubtful"
    r = sharia.screen({"name": "Aztronics", "sic_code": "3674", "sic_description": "SEMICONDUCTORS & RELATED DEVICES",
                       "description": "designs power semiconductors for industrial customers"})
    assert r["status"] == "compliant" and r["label"] == "شرعي (النشاط)"


def test_keyword_based_screen():
    assert sharia.screen({"name": "Lucky Casino Holdings", "sic_code": "7990"})["status"] == "non_compliant"
    # one weak hit inside a long description -> doubtful, two distinct hits -> non-compliant
    assert sharia.screen({"name": "Tech Co", "sic_code": "7372", "description": "software used by casino operators"})["status"] == "doubtful"
    assert sharia.screen({"name": "Tech Co", "sic_code": "7372", "description": "sportsbook and igaming platform"})["status"] == "non_compliant"
    assert sharia.screen({"name": "Green Leaf", "sic_code": "2833", "description": "cultivates cannabis and sells THC edibles"})["status"] == "non_compliant"
    assert sharia.screen({"name": "Defense Systems", "sic_code": "3812", "description": "defense electronics"})["status"] == "doubtful"
    assert sharia.screen(None)["status"] == "unknown"


def test_passes_modes_and_format():
    assert sharia.passes("doubtful", "lenient") and not sharia.passes("non_compliant", "lenient")
    assert not sharia.passes("doubtful", "strict") and sharia.passes("compliant", "strict")
    assert sharia.passes("non_compliant", "off")
    line = sharia.format_line(sharia.screen({"name": "X", "sic_code": "6022", "sic_description": "BANKS"}), net_debt_pct=45.0)
    assert "غير شرعي" in line and "يتجاوز الحد" in line


def test_whole_word_matching_avoids_false_positives():
    hc = sharia.screen({"name": "Nova Healthcare", "sic_code": "8000", "sic_description": "HEALTH SERVICES",
                        "description": "healthcare services provider for ethchlorvynol therapy and spacecraft crews; thin film sensors"})
    assert hc["status"] == "compliant", hc
    assert sharia.screen({"name": "Film Tech", "sic_code": "3674", "description": "thin-film semiconductor coatings"})["status"] == "compliant"
    assert sharia.screen({"name": "X", "sic_code": "7372", "description": "we operate a sports betting and wagering app"})["status"] == "non_compliant"
    assert sharia.screen({"name": "X", "sic_code": "7372", "description": "sells wines online"})["status"] == "doubtful"
    assert sharia.screen({"name": "Napa Wines Inc", "sic_code": "2084"})["status"] == "non_compliant"
