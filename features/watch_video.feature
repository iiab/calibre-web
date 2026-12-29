Feature: Watch a video
    A video opens on a page with a player, which offers its subtitles

    Scenario: Turn on the subtitles of a video
        Given Calibre-Web is running and I am logged in as admin
        When I upload a video with subtitles and open it at its third second

        Then it plays from its third second
        And its subtitles show once I turn them on
        And the way back leads to the video in the library
