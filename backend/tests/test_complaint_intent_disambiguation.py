from services.complaint_service import _disambiguate_missing_components


def test_keyboard_arrives_with_missing_keys_is_product_issue():
    message = "The customer ordered an external keyboard (Model: model a, Order ID: ORD12345678), and it arrived with missing keys."
    assert _disambiguate_missing_components(message, "delivery_issue") == "product_issue"


def test_received_device_with_missing_parts_is_product_issue():
    message = "The laptop arrived with some components missing."
    assert _disambiguate_missing_components(message, "delivery_issue") == "product_issue"


def test_whole_item_missing_from_parcel_remains_delivery_issue():
    message = "The package arrived but the keyboard is missing."
    assert _disambiguate_missing_components(message, "delivery_issue") == "delivery_issue"


def test_existing_product_issue_is_unchanged():
    message = "The keyboard keys stopped responding after a week."
    assert _disambiguate_missing_components(message, "product_issue") == "product_issue"
