from pathlib import Path

home_dir = Path("app", "lib", "pages", "home")

deep_links = home_dir / "home_deep_links.dart"
text = deep_links.read_text(encoding="utf-8")
assert "import 'package:omi/services/auth_service.dart';" not in text
text = text.replace(
    "import 'package:omi/env/env.dart';",
    "import 'package:omi/env/env.dart';\nimport 'package:omi/services/auth_service.dart';",
    1,
)
assert text.count("FirebaseAuth.instance.currentUser?.uid") == 6
text = text.replace("FirebaseAuth.instance.currentUser?.uid", "AuthService.instance.currentUid")
deep_links.write_text(text, encoding="utf-8")

item_list = home_dir / "item_list_sheet.dart"
item_text = item_list.read_text(encoding="utf-8")
assert "import 'package:omi/services/auth_service.dart';" not in item_text
item_text = item_text.replace(
    "import 'package:omi/env/env.dart';",
    "import 'package:omi/env/env.dart';\nimport 'package:omi/services/auth_service.dart';",
    1,
)
assert item_text.count("FirebaseAuth.instance.currentUser?.uid") == 2
item_text = item_text.replace("FirebaseAuth.instance.currentUser?.uid", "AuthService.instance.currentUid")
item_list.write_text(item_text, encoding="utf-8")

edit_receipt = Path("app", "lib", "pages", "chat", "widgets", "content_blocks", "edit_receipt_block.dart")
receipt_text = edit_receipt.read_text(encoding="utf-8")
assert "import 'package:omi/services/auth_service.dart';" not in receipt_text
receipt_text = receipt_text.replace(
    "import 'package:omi/env/env.dart';",
    "import 'package:omi/env/env.dart';\nimport 'package:omi/services/auth_service.dart';",
    1,
)
assert receipt_text.count("FirebaseAuth.instance.currentUser?.uid") == 2
receipt_text = receipt_text.replace("FirebaseAuth.instance.currentUser?.uid", "AuthService.instance.currentUid")
edit_receipt.write_text(receipt_text, encoding="utf-8")
