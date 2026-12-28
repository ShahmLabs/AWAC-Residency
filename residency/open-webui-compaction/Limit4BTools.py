"""Summary: Keep automatic tool definitions out of the 4B model's 4096-token context.
Description: Disable built-in tools for the saved Qwen 4B model. Skip the update when they are already disabled.
Example: python Limit4BTools.py

Name: Limit4BTools.py
Component: AWAC / Open WebUI
Maintainer: HomeLab
Execution: Run with Python inside the Open WebUI application environment.
Trigger: Manual configuration of qwen3.5:4b-q4_K_M
Parameters: None
Dependencies: asyncio and open_webui.models.models
Permissions: Read and update the Open WebUI model record.
Inputs: The saved capabilities for qwen3.5:4b-q4_K_M.
Outputs: No output on success, including when tools are already disabled.
Logging: Model commit message on change and Python traceback on failure.
ExitCodes: 0 on success, nonzero on an unhandled error.
SideEffects: Sets builtin_tools to false for this model only.
Recovery: Restore the previous built-in tools setting in the model editor.
"""

import asyncio

from open_webui.models.models import ModelForm, Models


async def main():
    model = await Models.get_model_by_id('qwen3.5:4b-q4_K_M')
    form = ModelForm.model_validate(model.model_dump())
    if form.meta.capabilities.get('builtin_tools') is False:
        return

    form.meta.capabilities['builtin_tools'] = False
    form.commit_message = 'Keep automatic tool definitions within the 4B context limit'
    await Models.update_model_by_id(model.id, form)


if __name__ == '__main__':
    asyncio.run(main())
