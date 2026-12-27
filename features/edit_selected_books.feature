Feature: Edit selected books
    Testing the edit of several books at once in the list of books

    Scenario: Set the language of all books
        Given Calibre-Web is running and I am logged in as admin
        And the library has a book
        When I select all books and type part of a language's name

        Then I should see the whole name suggested
        And each book takes the language I choose

    Scenario: Save part of a language's name
        Given Calibre-Web is running and I am logged in as admin
        And the library has a book
        When I select all books and type part of a language's name
        And I save it as it is

        Then I should see that it is no language
        And each book keeps its languages
