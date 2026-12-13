from plugins.platforms.discord.render import format_discord_message


class TestHorizontalRules:

    def test_dash_rule_dropped(self):
        text = "Para one.\n\n---\n\nPara two."
        out = format_discord_message(text)
        assert "---" not in out
        assert "Para one." in out
        assert "Para two." in out

    def test_asterisk_and_underscore_rules_dropped(self):
        assert "***" not in format_discord_message("a\n***\nb")
        assert "___" not in format_discord_message("a\n___\nb")

    def test_indented_rule_dropped(self):
        assert "---" not in format_discord_message("a\n  ---\nb")

    def test_bullet_list_dash_not_treated_as_rule(self):
        text = "- item one\n- item two"
        assert format_discord_message(text) == text

    def test_bold_text_not_treated_as_rule(self):
        text = "**bold text**"
        assert format_discord_message(text) == text

    def test_rule_inside_fence_untouched(self):
        text = "```\n---\n```"
        assert format_discord_message(text) == text


class TestDeepHeaders:

    def test_h4_collapses_to_h3(self):
        assert format_discord_message("#### Section") == "### Section"

    def test_h6_collapses_to_h3(self):
        assert format_discord_message("###### Deep") == "### Deep"

    def test_h3_unchanged(self):
        assert format_discord_message("### Fine") == "### Fine"

    def test_header_inside_fence_untouched(self):
        text = "```\n#### not a header\n```"
        assert format_discord_message(text) == text


class TestEmptyAndPassthrough:

    def test_empty_string(self):
        assert format_discord_message("") == ""

    def test_plain_text_unchanged(self):
        text = "Just some plain prose with no markdown oddities."
        assert format_discord_message(text) == text
