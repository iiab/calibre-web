Feature: Square covers
    Testing the look of the covers, which an admin sets at first and each person can switch

    Scenario Outline: Show square covers by default
        Given Calibre-Web is running and I am logged in as admin
        And the first page shows a book
        When I choose the theme <theme> and show square covers by default

        Then each cover on the first page sits whole in a square, over a blurred copy of itself
        And on a phone the rest of the square is <rest>
        And each cover has its own shape again once I uncheck the box

        Examples:
            | theme                | rest    |
            | Standard Theme       | blurred |
            | caliBlur! Dark Theme | plain   |

    Scenario Outline: Choose square covers for oneself
        Given Calibre-Web is running and I am logged in as admin
        And the first page shows a book
        And I browse as <person>
        When I press the button for square covers

        Then each cover on the first page sits whole in a square, over a blurred copy of itself
        And each cover has its own shape again once I press the button again

        Examples:
            | person             |
            | an admin           |
            | a guest on a phone |

    Scenario: Press the button on a page that was open for over an hour
        Given Calibre-Web is running and I am logged in as admin
        And the first page shows a book
        And I browse as an admin
        And the page has been open for over an hour
        When I press the button for square covers, which loads the page again
        And I press the button for square covers

        Then each cover on the first page sits whole in a square, over a blurred copy of itself
