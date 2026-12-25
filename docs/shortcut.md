# Build “Save to Photos”

No installed shortcut export is included: configured shortcuts can embed a bearer token and private server address. Build this on your own device, and keep the configured shortcut private.

1. Create a shortcut named **Save to Photos**. Enable Show in Share Sheet and accept URLs and text. If input is absent, ask for a URL (or explicitly use clipboard input if that is your preference).
2. Extract text from Shortcut Input. Match text with `https?://[^\s]+`, then get the first match. If no URL was found, show an alert and stop. Trailing prose punctuation is cleaned by the server on `v=2`.
3. URL-encode that URL. Create a URL using your own server base URL followed by `/dl?url=`, the encoded result, and `&v=2`. Do not encode the entire request URL. Optionally append numeric `&s=0&e=5` for a single-video clip.
4. Add **Get Contents of URL**, method GET, using that `&v=2` URL. Add header `Authorization` with value `Bearer YOUR_LOCAL_TOKEN`, replacing the placeholder locally with your token. Do not put the token in the query string.
5. Inspect the returned file's extension (**Get Details of Files → File Extension**):
   - If the extension is `txt`, display the returned text as an alert (**Show Alert** with the file contents) and **Stop This Shortcut**. Depending on OS version, HTTP errors may also stop **Get Contents of URL** directly and show the error without reaching this branch.
   - If the extension is `zip`, run **Extract Archive** on the returned file and assign the extracted files to a variable (for example, `Media`). Otherwise, assign the single returned file directly to that same `Media` variable.
6. Pass the `Media` variable to a single **Save to Photo Album** action (keeping one save action avoids duplicate iOS permission prompts), then optionally show a success notification. Grant only the permissions you intend when Shortcuts asks, and test with a post you are allowed to download.

Action names and variable selection differ slightly across Apple OS versions.

Never share a configured shortcut/export publicly. Remove both the authentication header value and private server address before sharing any future template.
