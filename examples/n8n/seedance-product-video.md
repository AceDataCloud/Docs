# Create a product video from one photo with Seedance

Turn a still product photo into a five-second 720p clip for a product page or a vertical social post. This [importable n8n workflow](seedance-product-video.json) uses built-in n8n nodes and Seedance 2.0 Fast through Ace Data Cloud.

## Set up the workflow

1. Download the JSON and choose **Import from File** in n8n. Keep the workflow inactive while you set it up.
2. In **Set product photo and shot**, paste a direct HTTPS URL for a product photo you have permission to use. The API must be able to fetch the image. Keep the sample studio push-in or describe another single camera move. Set `ratio` to `9:16` for vertical video or `16:9` for landscape, and compose the input photo for that format.
3. Create an n8n **Bearer Auth** credential with the raw [Ace Data Cloud application API key](https://platform.acedata.cloud/console/applications?utm_source=opensource&utm_medium=referral&utm_campaign=evergreen). Select the same credential in **Submit Seedance video** and **Get Seedance task**. Check access to generation and task lookup, your balance, and [current model pricing](https://platform.acedata.cloud/models?utm_source=opensource&utm_medium=referral&utm_campaign=evergreen).
4. Save the workflow and run **Start manually** once. Each run submits one paid generation. Keep **Retry On Fail** off in **Submit Seedance video**.

## Review and save the video

The workflow records the submitted task ID, then makes up to 40 lookups with a 15-second wait before each lookup. **Review and save video** shows `task_id`, `ratio`, and `video_url` only when the task has finished successfully and returned a video. Open the URL, compare the product shape, markings, and colors with your photo, and check for motion artifacts. If it passes your review, use your browser to save the MP4 to your asset folder.

If a lookup fails or the polling limit is reached, read `task_id` in **Record task ID** and use the [Seedance Tasks API](https://platform.acedata.cloud/documents/seedance-tasks) to look up that same task. The generation can continue after n8n stops polling. If submission times out before a task ID returns, check the original execution and Ace Data Cloud usage before manually running again.
