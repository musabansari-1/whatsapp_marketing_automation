"""Knowledge-base button scripts are found by template and label and sent whole."""

from __future__ import annotations

from app.domain.button_scripts import find_script, name_key

# Chunks as the 2 Dec 2026 Wellness Centres KB v2 was stored: the upload dropped the
# underscores from the template name, and each chunk starts with the previous one's tail.
TALK_AND_SOCIAL = (
    "or contact our team.\n📞 +91 93157 58104\n✉️ support@lifeherbagroup.com\n"
    "Team LifeHerba\nNatural Healing, Better Living. 🌱 wellnesscentersnew2nddec — reply "
    'to the "Visit Social Media" button. Template wellnesscentersnew2nddec, button Visit '
    "Social Media, send exactly this message:\nSee how LifeHerba helps wellness centres.\n"
    "🎥 Watch and share\nLinkedIn\nhttps://www.linkedin.com/feed/update/urn:li:activity:1\n"
    "Instagram\nhttps://www.instagram.com/reel/DgbyCYePVxG/\n"
    "LifeHerba. Natural Healing, Better Living."
)
INTERESTED_AND_REGISTER = (
    'registration prompts. wellnesscentersnew2nddec — reply to the "Interested" button. '
    "Template wellnesscentersnew2nddec, button Interested, send exactly this message:\n"
    "Thanks for your interest in LifeHerba! 🌿 Please share your centre name.\n\n"
    'wellnesscentersnew2nddec — reply to the "Register Now" button. Template '
    "wellnesscentersnew2nddec, button Register Now, send exactly this message:\n"
    "🌿 Register your wellness centre\nhttps://lifeherbagroup.com/for-wellness-centres"
)
OTHER_CAMPAIGN = (
    'practitioner_registration_started_2027 — reply to the "Visit Social Media" button. '
    "Template practitioner_registration_started_2027, send exactly this message:\n"
    "Old links\nhttps://www.instagram.com/reel/OLD/"
)
CHUNKS = [("c-other", OTHER_CAMPAIGN), ("c4", INTERESTED_AND_REGISTER), ("c5", TALK_AND_SOCIAL)]
TEMPLATE = "wellness_centers_new_2nd_dec"


def test_names_match_without_underscores() -> None:
    assert name_key(TEMPLATE) == name_key("wellnesscentersnew2nddec")
    assert name_key(r"wellness\_centers\_new\_2nd\_dec") == name_key(TEMPLATE)


def test_visit_social_media_gets_its_own_script_with_both_links() -> None:
    script = find_script(CHUNKS, template_name=TEMPLATE, label="Visit Social Media")

    assert script is not None
    assert script.chunk_id == "c5"
    assert script.text.startswith("See how LifeHerba helps wellness centres.")
    assert "https://www.linkedin.com/feed/update/urn:li:activity:1" in script.text
    assert "https://www.instagram.com/reel/DgbyCYePVxG/" in script.text
    assert script.text.endswith("LifeHerba. Natural Healing, Better Living.")
    assert "OLD" not in script.text


def test_a_typed_label_in_another_case_still_matches() -> None:
    script = find_script(CHUNKS, template_name=TEMPLATE, label="  visit social media ")

    assert script is not None and script.chunk_id == "c5"


def test_a_script_stops_at_the_blank_line_before_the_next_one() -> None:
    script = find_script(CHUNKS, template_name=TEMPLATE, label="Interested")

    assert script is not None
    assert script.text == (
        "Thanks for your interest in LifeHerba! 🌿 Please share your centre name."
    )


def test_a_script_stops_at_the_next_header_without_a_blank_line() -> None:
    joined = INTERESTED_AND_REGISTER.replace("\n\n", " ")
    script = find_script([("c", joined)], template_name=TEMPLATE, label="Interested")

    assert script is not None
    assert "Register" not in script.text


def test_the_other_campaign_keeps_its_own_script() -> None:
    script = find_script(
        CHUNKS, template_name="practitioner_registration_started_2027", label="Visit Social Media"
    )

    assert script is not None and script.chunk_id == "c-other"


def test_no_script_for_an_unknown_button_or_a_question() -> None:
    assert find_script(CHUNKS, template_name=TEMPLATE, label="Talk to Us") is None
    assert (
        find_script(
            CHUNKS,
            template_name=TEMPLATE,
            label="Can you tell me what the registration fee for my centre would be?",
        )
        is None
    )
    assert find_script(CHUNKS, template_name="unknown_template", label="Interested") is None


def test_a_header_cut_off_at_the_end_of_a_chunk_yields_nothing() -> None:
    cut = 'Some text. wellnesscentersnew2nddec — reply to the "Learn More" button.'
    assert find_script([("c", cut)], template_name=TEMPLATE, label="Learn More") is None


def test_the_longest_copy_wins_when_overlap_cut_one_short() -> None:
    whole = 'x — reply to the "Go" button. send exactly this message:\nline one\nline two'
    short = 'x — reply to the "Go" button. send exactly this message:\nline one'
    script = find_script([("short", short), ("whole", whole)], template_name="x", label="Go")

    assert script is not None and script.chunk_id == "whole"
