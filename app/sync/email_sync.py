"""Pull emails from Microsoft Graph API or Gmail API."""

import httpx


async def fetch_microsoft_emails(access_token: str, delta_link: str | None = None) -> dict:
    """Fetch emails from Microsoft Graph. Uses delta query for incremental sync.

    Returns dict with 'messages' list and 'delta_link' for next sync.
    """
    if delta_link:
        url = delta_link
    else:
        # Initial sync: get last 30 days of emails
        url = (
            "https://graph.microsoft.com/v1.0/me/messages"
            "?$select=subject,from,receivedDateTime,body,isRead"
            "&$top=50"
            "&$orderby=receivedDateTime desc"
        )

    messages = []
    async with httpx.AsyncClient() as client:
        while url:
            response = await client.get(
                url, headers={"Authorization": f"Bearer {access_token}"}
            )
            response.raise_for_status()
            data = response.json()
            messages.extend(data.get("value", []))

            # Follow pagination
            url = data.get("@odata.nextLink")

            # Save delta link for incremental sync
            new_delta_link = data.get("@odata.deltaLink")

    return {
        "messages": messages,
        "delta_link": new_delta_link or delta_link,
    }


async def fetch_google_emails(access_token: str, page_token: str | None = None) -> dict:
    """Fetch emails from Gmail API.

    Returns dict with 'messages' list and 'page_token' for next page.
    """
    url = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
    params = {"maxResults": 50}
    if page_token:
        params["pageToken"] = page_token

    messages = []
    async with httpx.AsyncClient() as client:
        # Get message IDs
        response = await client.get(
            url,
            params=params,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        response.raise_for_status()
        data = response.json()

        # Fetch full message for each ID
        for msg_stub in data.get("messages", []):
            msg_response = await client.get(
                f"{url}/{msg_stub['id']}",
                params={"format": "metadata", "metadataHeaders": ["Subject", "From", "Date"]},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if msg_response.status_code == 200:
                messages.append(msg_response.json())

    return {
        "messages": messages,
        "page_token": data.get("nextPageToken"),
    }
